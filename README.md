# Smart Attendance System

## Setup

1.  **Install Dependencies**:
    ```bash
    pip install -r requirements.txt
    ```
    *Note: You need CMake installed for `dlib` (a dependency of `face_recognition`).*

2.  **Initialize Database**:
    ```bash
    python init_db.py
    ```
    This will create the database and a default admin user:
    *   Email: `velanm.cse2024@citchennai.net`
    *   Password: `velan`

3.  **Run the Application**:
    ```bash
    python run.py
    ```

4.  **Usage**:
    *   Go to `http://127.0.0.1:5000`.
    *   Login with the admin credentials.
    *   Go to "Manage Users" to add students/teachers. Upload a clear photo of their face.
    *   Go to "Live Monitor" to start the face recognition system.

## Features
*   **User Management**: Add/Edit users with roles.
*   **Face Recognition**: Automatically detects and identifies users from the webcam.
*   **Attendance**: Marks attendance once per day per user.
*   **Dashboard**: View stats and logs.

## Requirements
*   Python 3.x
*   Webcam
