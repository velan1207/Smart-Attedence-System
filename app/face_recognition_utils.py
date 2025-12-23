import face_recognition
import cv2
import numpy as np
from app.models import User, FraudLog
from app import db
import os
from datetime import datetime, timedelta

class FaceRecognitionSystem:
    def __init__(self):
        self.known_face_encodings = []
        self.known_face_ids = []
        self.known_face_names = []
        
        # Blink Detection State
        self.blink_status = {} # user_id -> {"closed_frames": 0, "verified": False}
        self.EYE_AR_THRESH = 0.25
        self.EYE_AR_CONSEC_FRAMES = 2
        
        # Fraud Detection State
        self.fraud_history = {} # key (user_id or name) -> {"count": 0, "last_time": datetime}

        # Latest recognition metrics per user (for Attendance Intelligence Engine)
        # user_id -> {"recognition_confidence": float, "liveness_score": float, "borderline": bool, "timestamp": datetime}
        self.last_metrics = {}

    def load_known_faces(self, app):
        """Loads face encodings from the database into memory."""
        with app.app_context():
            users = User.query.filter(User.face_encoding.isnot(None)).all()
            self.known_face_encodings = []
            self.known_face_ids = []
            self.known_face_names = []
            for user in users:
                encoding = user.get_face_encoding()
                if encoding:
                    self.known_face_encodings.append(np.array(encoding))
                    self.known_face_ids.append(user.id)
                    self.known_face_names.append(user.username)
            print(f"Loaded {len(self.known_face_encodings)} known faces.")

    def get_face_encoding_from_image(self, image_path):
        """Generates a face encoding for a given image file."""
        try:
            image = face_recognition.load_image_file(image_path)
            encodings = face_recognition.face_encodings(image)
            if len(encodings) > 0:
                return encodings[0]
            return None
        except Exception as e:
            print(f"Error processing image {image_path}: {e}")
            return None

    def eye_aspect_ratio(self, eye):
        # Compute the euclidean distances between the two sets of
        # vertical eye landmarks (x, y)-coordinates
        A = np.linalg.norm(np.array(eye[1]) - np.array(eye[5]))
        B = np.linalg.norm(np.array(eye[2]) - np.array(eye[4]))

        # Compute the euclidean distance between the horizontal
        # eye landmark (x, y)-coordinates
        C = np.linalg.norm(np.array(eye[0]) - np.array(eye[3]))

        # Compute the eye aspect ratio
        ear = (A + B) / (2.0 * C)
        return ear

    def detect_spoof(self, frame, face_box):
        """
        Checks for potential spoofing indicators:
        1. Phone borders (rectangular shapes around face)
        2. Screen reflections/glare
        Returns (is_spoof, reason)
        """
        top, right, bottom, left = face_box
        h, w = frame.shape[:2]
        
        # --- 1. Border Detection (Phone/Tablet bezel) ---
        # Expand ROI to look for device bezels
        pad_x = int((right - left) * 0.5)
        pad_y = int((bottom - top) * 0.5)
        
        roi_y1 = max(0, top - pad_y)
        roi_y2 = min(h, bottom + pad_y)
        roi_x1 = max(0, left - pad_x)
        roi_x2 = min(w, right + pad_x)
        
        roi = frame[roi_y1:roi_y2, roi_x1:roi_x2]
        if roi.size == 0: return False, ""

        # Edge Detection
        gray_roi = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        blurred_roi = cv2.GaussianBlur(gray_roi, (5, 5), 0)
        edges = cv2.Canny(blurred_roi, 50, 150)
        
        # Find Contours
        contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        
        for cnt in contours:
            # Filter small noise (raise threshold a bit to reduce false positives)
            if cv2.contourArea(cnt) < 1500:
                continue
            
            # Approximate contour to polygon
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, 0.04 * peri, True)
            
            # If it has 4 points, it might be a rectangle (phone/photo frame)
            if len(approx) == 4:
                x, y, w_rect, h_rect = cv2.boundingRect(approx)
                
                # Check if it is a reasonable size relative to the face
                # A phone bezel usually surrounds the face
                face_width = right - left
                face_height = bottom - top
                
                # If the rectangle is significantly larger than the face, it is suspicious
                if w_rect > face_width * 1.3 and h_rect > face_height * 1.3:
                    # And not TOO big (like a door frame)
                    if w_rect < face_width * 3.0:
                        return True, "Phone Border Detected"

        # --- 2. Glare/Reflection Detection ---
        # Screens often have strong specular highlights (pure white pixels)
        face_roi = frame[top:bottom, left:right]
        if face_roi.size > 0:
            hsv_face = cv2.cvtColor(face_roi, cv2.COLOR_BGR2HSV)
            v_channel = hsv_face[:,:,2]
            
            # Count pixels that are very bright (near 255)
            bright_pixels = np.sum(v_channel > 250)
            total_pixels = face_roi.shape[0] * face_roi.shape[1]
            
            # If a large portion of the face is blown out white, it might be screen glare.
            # Use a higher threshold to avoid flagging normal lighting as fraud.
            if bright_pixels / total_pixels > 0.10:
                return True, "Screen Glare Detected"

        return False, ""

    def log_fraud(self, app, user_id, name, fraud_type, frame):
        """Logs a fraud attempt to the database and saves the image."""
        
        # --- Rate Limiting Logic ---
        key = user_id if user_id else name
        now = datetime.now()
        
        if key not in self.fraud_history:
            self.fraud_history[key] = {"last_time": datetime.min}
        
        history = self.fraud_history[key]
        
        # Minimum 8 seconds gap between captures for the same user
        if (now - history["last_time"]).total_seconds() < 8:
            return

        with app.app_context():
            # Save image
            timestamp = now.strftime("%Y%m%d_%H%M%S")
            # Sanitize filename
            safe_name = "".join([c for c in name if c.isalpha() or c.isdigit() or c in "._-"]).strip()
            filename = f"fraud_{timestamp}_{safe_name}.jpg"
            
            save_dir = os.path.join(app.root_path, "static/fraud_captures")
            if not os.path.exists(save_dir):
                os.makedirs(save_dir)
            
            filepath = os.path.join(save_dir, filename)
            cv2.imwrite(filepath, frame)
            
            # Log to DB
            log = FraudLog(user_id=user_id, name=name, fraud_type=fraud_type, image_file=filename)
            db.session.add(log)
            db.session.commit()
            print(f"Fraud logged: {name} - {fraud_type}")
            
            # Update last time
            history["last_time"] = now

    def detect_faces(self, frame, app):
        """
        Processes a video frame to detect and recognize faces.
        Returns the frame with bounding boxes and names, and a list of recognized user IDs.
        """
        # Resize frame of video to 1/4 size for faster face recognition processing
        small_frame = cv2.resize(frame, (0, 0), fx=0.25, fy=0.25)
        
        # Convert the image from BGR color (which OpenCV uses) to RGB color (which face_recognition uses)
        rgb_small_frame = cv2.cvtColor(small_frame, cv2.COLOR_BGR2RGB)

        # Find all the faces and face encodings in the current frame of video
        face_locations = face_recognition.face_locations(rgb_small_frame)
        face_encodings = face_recognition.face_encodings(rgb_small_frame, face_locations)
        
        # Get landmarks for blink detection
        face_landmarks_list = face_recognition.face_landmarks(rgb_small_frame, face_locations)

        face_names = []
        recognized_ids = []
        status_labels = []

        for idx, (face_encoding, landmarks) in enumerate(zip(face_encodings, face_landmarks_list)):
            # Scale up face location for spoof check on full resolution frame
            top_s, right_s, bottom_s, left_s = face_locations[idx]
            top = top_s * 4
            right = right_s * 4
            bottom = bottom_s * 4
            left = left_s * 4
            
            # --- Spoof Detection Check ---
            is_spoof, spoof_reason = self.detect_spoof(frame, (top, right, bottom, left))
            
            # Try to recognize ANYWAY to know who it is (for logging)
            matches = face_recognition.compare_faces(self.known_face_encodings, face_encoding)
            name = "Unknown"
            user_id = None
            
            face_distances = face_recognition.face_distance(self.known_face_encodings, face_encoding)
            if len(face_distances) > 0:
                best_match_index = np.argmin(face_distances)
                best_distance = face_distances[best_match_index]
                if matches[best_match_index]:
                    user_id = self.known_face_ids[best_match_index]
                    name = self.known_face_names[best_match_index]

                # Map distance to a confidence score and then clamp upwards
                # so that valid matches are treated with high confidence.
                max_dist = 0.6
                raw_conf = 1.0 - min(best_distance / max_dist, 1.0)
                recognition_confidence = float(max(0.0, min(1.0, raw_conf)))

                # If we have a valid match, treat it as high confidence to
                # avoid unnecessarily rejecting genuine users.
                if matches[best_match_index]:
                    recognition_confidence = max(recognition_confidence, 0.85)
            else:
                recognition_confidence = 0.0

            # Only log fraud for unknowns if spoof is detected
            if is_spoof:
                face_names.append("Spoofing Attempt")
                status_labels.append(spoof_reason)
                self.log_fraud(app, user_id, name, spoof_reason, frame)
                continue

            # If not spoof, proceed with normal verification
            verified = False
            if user_id:
                # --- Blink Detection Logic ---
                if user_id not in self.blink_status:
                    self.blink_status[user_id] = {"closed_frames": 0, "verified": False}
                
                left_eye = landmarks["left_eye"]
                right_eye = landmarks["right_eye"]
                
                leftEAR = self.eye_aspect_ratio(left_eye)
                rightEAR = self.eye_aspect_ratio(right_eye)
                ear = (leftEAR + rightEAR) / 2.0
                
                if ear < self.EYE_AR_THRESH:
                    self.blink_status[user_id]["closed_frames"] += 1
                else:
                    # If eyes were closed for sufficient frames, it is a blink
                    if self.blink_status[user_id]["closed_frames"] >= self.EYE_AR_CONSEC_FRAMES:
                        self.blink_status[user_id]["verified"] = True
                    self.blink_status[user_id]["closed_frames"] = 0
                    
                verified = self.blink_status[user_id]["verified"]
                
                if verified:
                    recognized_ids.append(user_id)
                    status_labels.append("Verified")
                else:
                    status_labels.append("Blink to Verify")

                # --- Liveness & borderline metrics for intelligence engine ---
                # Simple liveness score: fully 1.0 once blink-verified, lower otherwise.
                if verified:
                    liveness_score = 1.0
                else:
                    # Eyes seen but not yet enough frames – treat as partial liveness.
                    liveness_score = 0.6

                # Borderline: valid match but with relatively low confidence.
                # Now that we clamp genuine matches upwards, this will only
                # trigger for very weak recognitions.
                borderline = recognition_confidence < 0.6

                self.last_metrics[user_id] = {
                    "recognition_confidence": recognition_confidence,
                    "liveness_score": liveness_score,
                    "borderline": borderline,
                    "timestamp": datetime.now(),
                }
            else:
                status_labels.append("Unknown")

            face_names.append(name)

        # Display the results
        for (top, right, bottom, left), name, status in zip(face_locations, face_names, status_labels):
            # Scale back up face locations since the frame we detected in was scaled to 1/4 size
            top *= 4
            right *= 4
            bottom *= 4
            left *= 4

            # Draw a box around the face
            if status == "Verified":
                color = (0, 255, 0) # Green
            elif status == "Blink to Verify":
                color = (0, 165, 255) # Orange
            elif "Spoof" in status or "Glare" in status or "Border" in status:
                color = (0, 0, 0) # Black/Dark for spoof
            else:
                color = (0, 0, 255) # Red

            cv2.rectangle(frame, (left, top), (right, bottom), color, 2)

            # Draw a label with a name below the face
            cv2.rectangle(frame, (left, bottom - 35), (right, bottom), color, cv2.FILLED)
            font = cv2.FONT_HERSHEY_DUPLEX
            
            display_text = f"{name} ({status})" if name != "Unknown" else "Unknown"
            if "Spoof" in name:
                 display_text = f"ALERT: {status}"
                 
            cv2.putText(frame, display_text, (left + 6, bottom - 6), font, 0.6, (255, 255, 255), 1)

        return frame, recognized_ids

    def get_last_metrics(self, user_id):
        """Return the most recent metrics for a user, with safe defaults."""
        metrics = self.last_metrics.get(user_id, {})
        if not metrics:
            return {"recognition_confidence": 1.0, "liveness_score": 1.0, "borderline": False}
        return metrics

# Initialize the system
face_system = FaceRecognitionSystem()
