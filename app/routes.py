from flask import Blueprint, render_template, url_for, flash, redirect, request, Response, jsonify, current_app, send_from_directory
from app import db, bcrypt
from app.models import (
    User,
    Attendance,
    FraudLog,
    ActivityLog,
    AcademicClass,
    Section,
    ClassSchedule,
    StudentSection,
    SectionTeacher,
)
from app.attendance_intelligence import AttendanceIntelligence
from app.face_recognition_utils import face_system
from app.attendance_intelligence import evaluate_and_decide_attendance
from app.decorators import role_required, admin_required, teacher_or_admin_required
from flask_login import login_user, current_user, logout_user, login_required
import secrets
import os
from PIL import Image
import cv2
from datetime import datetime, date, timedelta
from collections import defaultdict
from sqlalchemy import func, and_
import csv
from io import StringIO
import io
import pandas as pd

# PDF generation
from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet

main = Blueprint("main", __name__)

# --- Helper Functions ---

def save_picture(form_picture):
    """Save and resize uploaded picture."""
    random_hex = secrets.token_hex(8)
    _, f_ext = os.path.splitext(form_picture.filename)
    picture_fn = random_hex + f_ext
    picture_path = os.path.join(current_app.config["UPLOAD_FOLDER"], picture_fn)

    # Resize image to save space and standardize
    output_size = (400, 400)
    i = Image.open(form_picture)
    i.thumbnail(output_size)
    i.save(picture_path)

    return picture_fn, picture_path

def _get_active_section_for_user(user_id):
    """Return the section_id for the current user based on enrollment.

    If a student is enrolled in multiple sections, pick the first one.
    This keeps the pipeline simple; admins can refine enrollments.
    """
    link = StudentSection.query.filter_by(student_id=user_id).first()
    return link.section_id if link else None


def _resolve_attendance_status_for_time(section_id, now):
    """Determine attendance status (Present/Late/Out of Time/None) based on schedules.

    Returns a tuple (status, effective_section_id), where status may be:
    - "Present" (on time)
    - "Late" (within policy window when marked late)
    - "Out of Time" (explicitly out-of-time status)
    - None (do not mark)
    """
    if section_id is None:
        return "Present", None  # Fallback: mark present without class context

    now_dt = now
    weekday = now_dt.weekday()  # 0=Mon
    current_time = now_dt.time()

    schedules = ClassSchedule.query.filter_by(section_id=section_id, day_of_week=weekday, is_active=True).all()
    if not schedules:
        # No schedule defined: default to present but keep section linkage
        return "Present", section_id

    for sched in schedules:
        if sched.start_time <= current_time <= sched.end_time:
            # Inside the main window -> on-time present
            return "Present", section_id
        elif current_time > sched.end_time:
            # After window: depends on policy
            if sched.policy == "late":
                return "Late", section_id
            if sched.policy == "out_of_time":
                return "Out of Time", section_id
            # policy == ignore
            return None, section_id

    # Before the first window of the day: don't mark yet
    return None, section_id


def mark_attendance(user_id):
    """Mark attendance for a user, once per day, honoring class/section windows."""
    today = date.today()

    now_dt = datetime.now()
    section_id = _get_active_section_for_user(user_id)
    status, effective_section_id = _resolve_attendance_status_for_time(section_id, now_dt)

    if status is None:
        # Outside allowed window with ignore policy or too early
        return False

    existing = Attendance.query.filter(
        Attendance.user_id == user_id,
        db.func.date(Attendance.timestamp) == today,
        Attendance.section_id == effective_section_id,
    ).first()
    
    if not existing:
        attendance = Attendance(
            user_id=user_id,
            section_id=effective_section_id,
            status=status,
            check_in_time=now_dt,
            verification_method="face",
        )
        db.session.add(attendance)
        db.session.commit()
        print(f"Attendance marked for User {user_id} (status={status}, section_id={effective_section_id})")
        return True
    return False

def log_activity(action, details=None, user_id=None):
    """Log an activity to the database."""
    try:
        log = ActivityLog(
            user_id=user_id or (current_user.id if current_user.is_authenticated else None),
            action=action,
            details=details,
            ip_address=request.remote_addr if request else None
        )
        db.session.add(log)
        db.session.commit()
    except Exception as e:
        print(f"Error logging activity: {e}")

# --- Authentication Routes ---

@main.route("/")
def index():
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))
    return redirect(url_for("main.login"))

@main.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))
    
    if request.method == "POST":
        email = request.form.get("email")
        password = request.form.get("password")
        remember = request.form.get("remember", False)
        
        user = User.query.filter_by(email=email).first()
        if user and bcrypt.check_password_hash(user.password, password):
            if not user.is_active:
                flash("Your account has been deactivated. Contact administrator.", "danger")
                return render_template("login.html", title="Login")
            
            login_user(user, remember=remember)
            user.last_login = datetime.now()
            db.session.commit()
            
            log_activity("User Login", f"User {user.username} logged in")
            
            next_page = request.args.get("next")
            flash(f"Welcome back, {user.username}!", "success")
            return redirect(next_page) if next_page else redirect(url_for("main.dashboard"))
        else:
            flash("Login Unsuccessful. Please check email and password.", "danger")
            log_activity("Failed Login Attempt", f"Failed login for email: {email}")
    
    return render_template("login.html", title="Login")

@main.route("/logout")
@login_required
def logout():
    log_activity("User Logout", f"User {current_user.username} logged out")
    logout_user()
    flash("You have been logged out.", "info")
    return redirect(url_for("main.login"))


@main.route("/signup", methods=["GET", "POST"])
def signup():
    """Student self-registration page."""
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))
    
    # Get available classes and sections for enrollment
    classes = AcademicClass.query.order_by(AcademicClass.name).all()
    sections = Section.query.order_by(Section.class_id, Section.name).all()
    
    if request.method == "POST":
        username = request.form.get("username")
        email = request.form.get("email")
        password = request.form.get("password")
        confirm_password = request.form.get("confirm_password")
        section_id = request.form.get("section_id", type=int)
        
        # Validation
        if password != confirm_password:
            flash("Passwords do not match!", "danger")
            return render_template("signup.html", title="Student Sign Up", classes=classes, sections=sections)
        
        if User.query.filter_by(email=email).first():
            flash("Email already registered! Please login instead.", "danger")
            return render_template("signup.html", title="Student Sign Up", classes=classes, sections=sections)
        
        if User.query.filter_by(username=username).first():
            flash("Username already taken!", "danger")
            return render_template("signup.html", title="Student Sign Up", classes=classes, sections=sections)
        
        # Create student user
        hashed_password = bcrypt.generate_password_hash(password).decode("utf-8")
        user = User(username=username, email=email, password=hashed_password, role="student")
        
        # Handle profile picture upload
        if "image" in request.files:
            image_file = request.files["image"]
            if image_file.filename != "":
                pic_filename, pic_path = save_picture(image_file)
                user.image_file = pic_filename
                
                # Generate face encoding
                encoding = face_system.get_face_encoding_from_image(pic_path)
                if encoding is not None:
                    user.set_face_encoding(encoding)
                    flash("Face registered successfully for Face ID login!", "success")
                else:
                    flash("No face detected in photo. You can update it later in your profile.", "warning")
        
        db.session.add(user)
        db.session.commit()
        
        # Enroll in section if selected
        if section_id:
            try:
                enrollment = StudentSection(student_id=user.id, section_id=section_id)
                db.session.add(enrollment)
                db.session.commit()
                section = Section.query.get(section_id)
                flash(f"Enrolled in {section.academic_class.name} - Section {section.name}", "info")
            except Exception as e:
                db.session.rollback()
                flash("Could not enroll in section. Please contact administrator.", "warning")
        
        face_system.load_known_faces(current_app._get_current_object())
        log_activity("Student Signup", f"New student registered: {username}")
        
        flash("Account created successfully! Please login.", "success")
        return redirect(url_for("main.login"))
    
    return render_template("signup.html", title="Student Sign Up", classes=classes, sections=sections)

# --- Dashboard Routes ---

@main.route("/dashboard")
@login_required
def dashboard():
    today = date.today()
    
    # Role-based statistics
    if current_user.role == "student":
        # Student sees only their own data
        my_attendance = Attendance.query.filter_by(user_id=current_user.id).count()
        total_days = (datetime.now() - current_user.created_at).days + 1
        attendance_rate = round((my_attendance / max(total_days, 1)) * 100, 1)
        
        # Count enrolled sections
        enrolled_sections = StudentSection.query.filter_by(student_id=current_user.id).count()
        
        recent_attendance = Attendance.query.filter_by(user_id=current_user.id)\
            .order_by(Attendance.timestamp.desc()).limit(10).all()
        
        return render_template("dashboard.html", 
            title="My Dashboard",
            my_attendance=my_attendance,
            attendance_rate=attendance_rate,
            enrolled_sections=enrolled_sections,
            recent_attendance=recent_attendance,
            is_student=True,
            is_teacher=False
        )
    
    # Teacher Dashboard - Section-specific view
    if current_user.role == "teacher":
        # Get teacher's assigned section
        teacher_section = Section.query.filter_by(primary_teacher_id=current_user.id).first()
        
        if not teacher_section:
            # Teacher not assigned to any section
            return render_template("dashboard.html",
                title="Teacher Dashboard",
                is_student=False,
                is_teacher=True,
                no_section=True,
                recent_attendance=[],
                recent_activities=[]
            )
        
        # Get students enrolled in this section
        enrolled_student_ids = [link.student_id for link in teacher_section.student_links]
        total_students_in_section = len(enrolled_student_ids)
        
        # Today's attendance for this section
        section_today_attendance = Attendance.query.filter(
            db.func.date(Attendance.timestamp) == today,
            Attendance.section_id == teacher_section.id
        ).count()
        
        # Today's late for this section
        section_today_late = Attendance.query.filter(
            db.func.date(Attendance.timestamp) == today,
            Attendance.section_id == teacher_section.id,
            Attendance.status == "Late"
        ).count()
        
        # Attendance rate for section today
        section_attendance_rate = round((section_today_attendance / max(total_students_in_section, 1)) * 100, 1)
        
        # Weekly attendance trend for this section
        section_weekly_labels = []
        section_weekly_present = []
        section_weekly_late = []
        for i in range(6, -1, -1):
            day = today - timedelta(days=i)
            section_weekly_labels.append(day.strftime("%a"))
            present_count = Attendance.query.filter(
                db.func.date(Attendance.timestamp) == day,
                Attendance.section_id == teacher_section.id,
                Attendance.status == "Present"
            ).count()
            late_count = Attendance.query.filter(
                db.func.date(Attendance.timestamp) == day,
                Attendance.section_id == teacher_section.id,
                Attendance.status == "Late"
            ).count()
            section_weekly_present.append(present_count)
            section_weekly_late.append(late_count)
        
        # Status counts for pie chart (this section, all time)
        section_present_count = Attendance.query.filter(
            Attendance.section_id == teacher_section.id,
            Attendance.status == "Present"
        ).count()
        section_late_count = Attendance.query.filter(
            Attendance.section_id == teacher_section.id,
            Attendance.status == "Late"
        ).count()
        section_out_of_time = Attendance.query.filter(
            Attendance.section_id == teacher_section.id,
            Attendance.status == "Out of Time"
        ).count()
        
        # Absent students today (enrolled but not marked)
        marked_today_ids = [a.user_id for a in Attendance.query.filter(
            db.func.date(Attendance.timestamp) == today,
            Attendance.section_id == teacher_section.id
        ).all()]
        absent_today = [sid for sid in enrolled_student_ids if sid not in marked_today_ids]
        absent_students = User.query.filter(User.id.in_(absent_today)).all() if absent_today else []
        
        # Recent attendance for this section
        section_recent_attendance = Attendance.query.filter(
            Attendance.section_id == teacher_section.id
        ).order_by(Attendance.timestamp.desc()).limit(10).all()
        
        # Top attendees in this section
        section_top_attendees = db.session.query(
            User.username,
            func.count(Attendance.id).label("count"),
            func.min(Attendance.timestamp).label("first_attendance")
        ).join(Attendance).filter(
            Attendance.section_id == teacher_section.id
        ).group_by(User.id).order_by(
            func.count(Attendance.id).desc(),
            func.min(Attendance.timestamp).asc()
        ).limit(5).all()
        
        # Low attendance students in this section (last 30 days)
        total_days = 30
        cutoff_date = today - timedelta(days=total_days)
        low_attendance_students = []
        for student_id in enrolled_student_ids:
            student = User.query.get(student_id)
            if student:
                count = Attendance.query.filter(
                    Attendance.user_id == student_id,
                    Attendance.section_id == teacher_section.id,
                    Attendance.timestamp >= datetime.combine(cutoff_date, datetime.min.time())
                ).count()
                rate = round((count / total_days) * 100, 1)
                if rate < 50:
                    low_attendance_students.append({
                        "user": student,
                        "count": count,
                        "rate": rate
                    })
        
        # Sort by rate ascending (worst first)
        low_attendance_students.sort(key=lambda x: x["rate"])
        
        return render_template("dashboard.html",
            title="Teacher Dashboard",
            is_student=False,
            is_teacher=True,
            no_section=False,
            teacher_section=teacher_section,
            total_students_in_section=total_students_in_section,
            section_today_attendance=section_today_attendance,
            section_today_late=section_today_late,
            section_attendance_rate=section_attendance_rate,
            weekly_labels=section_weekly_labels,
            weekly_present=section_weekly_present,
            weekly_late=section_weekly_late,
            present_count=section_present_count,
            late_count=section_late_count,
            out_of_time_count=section_out_of_time,
            absent_students=absent_students,
            recent_attendance=section_recent_attendance,
            section_top_attendees=section_top_attendees,
            low_attendance_students=low_attendance_students
        )
    
    # Admin Dashboard
    total_users = User.query.count()
    total_students = User.query.filter_by(role="student").count()
    total_teachers = User.query.filter_by(role="teacher").count()
    
    # Class and section counts
    total_classes = AcademicClass.query.count()
    total_sections = Section.query.count()
    
    # Today's attendance
    today_attendance = Attendance.query.filter(
        db.func.date(Attendance.timestamp) == today
    ).count()
    
    # Today's late arrivals
    today_late = Attendance.query.filter(
        db.func.date(Attendance.timestamp) == today,
        Attendance.status == "Late"
    ).count()
    
    # Attendance rate today
    attendance_rate = round((today_attendance / max(total_students, 1)) * 100, 1)
    
    # Fraud attempts today
    fraud_today = FraudLog.query.filter(
        db.func.date(FraudLog.timestamp) == today
    ).count()
    
    # Total fraud attempts
    total_fraud = FraudLog.query.count()
    
    # Active users (logged in within last 24 hours)
    yesterday = datetime.now() - timedelta(hours=24)
    active_users = User.query.filter(User.last_login >= yesterday).count()
    
    # Recent activities
    recent_attendance = Attendance.query.order_by(Attendance.timestamp.desc()).limit(5).all()
    recent_activities = ActivityLog.query.order_by(ActivityLog.timestamp.desc()).limit(10).all()
    
    # Weekly attendance trend (last 7 days) - separate present and late
    weekly_labels = []
    weekly_present = []
    weekly_late = []
    for i in range(6, -1, -1):
        day = today - timedelta(days=i)
        weekly_labels.append(day.strftime("%a"))
        present_count = Attendance.query.filter(
            db.func.date(Attendance.timestamp) == day,
            Attendance.status == "Present"
        ).count()
        late_count = Attendance.query.filter(
            db.func.date(Attendance.timestamp) == day,
            Attendance.status == "Late"
        ).count()
        weekly_present.append(present_count)
        weekly_late.append(late_count)
    
    # Status counts for pie chart (all time or this week)
    present_count = Attendance.query.filter(Attendance.status == "Present").count()
    late_count = Attendance.query.filter(Attendance.status == "Late").count()
    out_of_time_count = Attendance.query.filter(Attendance.status == "Out of Time").count()
    
    return render_template("dashboard.html", 
        title="Dashboard",
        total_users=total_users,
        total_students=total_students,
        total_teachers=total_teachers,
        total_classes=total_classes,
        total_sections=total_sections,
        today_attendance=today_attendance,
        today_late=today_late,
        attendance_rate=attendance_rate,
        fraud_today=fraud_today,
        total_fraud=total_fraud,
        active_users=active_users,
        recent_attendance=recent_attendance,
        recent_activities=recent_activities,
        weekly_labels=weekly_labels,
        weekly_present=weekly_present,
        weekly_late=weekly_late,
        present_count=present_count,
        late_count=late_count,
        out_of_time_count=out_of_time_count,
        is_student=False,
        is_teacher=False
    )

# --- User Management Routes ---

@main.route("/users")
@login_required
@admin_required
def users():
    users = User.query.all()
    return render_template("users.html", users=users)

@main.route("/profile")
@login_required
def profile():
    """View own profile - accessible by all roles."""
    user = current_user
    attendance_count = Attendance.query.filter_by(user_id=user.id).count()
    recent_attendance = Attendance.query.filter_by(user_id=user.id)\
        .order_by(Attendance.timestamp.desc()).limit(10).all()
    
    return render_template("profile.html", 
        user=user, 
        attendance_count=attendance_count,
        recent_attendance=recent_attendance
    )

@main.route("/user/new", methods=["GET", "POST"])
@login_required
@admin_required
def new_user():
    # Get available classes and sections for student enrollment
    classes = AcademicClass.query.order_by(AcademicClass.name).all()
    sections = Section.query.order_by(Section.class_id, Section.name).all()
    
    if request.method == "POST":
        username = request.form.get("username")
        email = request.form.get("email")
        password = request.form.get("password")
        role = request.form.get("role")
        section_id = request.form.get("section_id", type=int)
        
        # Check if user already exists
        if User.query.filter_by(email=email).first():
            flash("Email already registered!", "danger")
            return render_template("create_user.html", title="New User", classes=classes, sections=sections)
        
        if User.query.filter_by(username=username).first():
            flash("Username already taken!", "danger")
            return render_template("create_user.html", title="New User", classes=classes, sections=sections)
        
        hashed_password = bcrypt.generate_password_hash(password).decode("utf-8")
        user = User(username=username, email=email, password=hashed_password, role=role)
        
        if "image" in request.files:
            image_file = request.files["image"]
            if image_file.filename != "":
                pic_filename, pic_path = save_picture(image_file)
                user.image_file = pic_filename
                
                # Generate encoding
                encoding = face_system.get_face_encoding_from_image(pic_path)
                if encoding is not None:
                    user.set_face_encoding(encoding)
                    flash("Face encoding generated successfully!", "success")
                else:
                    flash("No face detected in the uploaded image!", "warning")

        db.session.add(user)
        db.session.commit()
        
        # If student and section selected, create enrollment
        if role == "student" and section_id:
            try:
                enrollment = StudentSection(student_id=user.id, section_id=section_id)
                db.session.add(enrollment)
                db.session.commit()
                section = Section.query.get(section_id)
                flash(f"Student enrolled in {section.academic_class.name} - Section {section.name}", "info")
            except Exception as e:
                db.session.rollback()
                flash("Failed to enroll student in section. Student may already be enrolled elsewhere.", "warning")
        
        face_system.load_known_faces(current_app._get_current_object())
        log_activity("User Created", f"Created user: {username} with role: {role}")
        
        flash("User has been created!", "success")
        return redirect(url_for("main.users"))
        
    return render_template("create_user.html", title="New User", classes=classes, sections=sections)

@main.route("/user/<int:user_id>/update", methods=["GET", "POST"])
@login_required
def update_user(user_id):
    user = User.query.get_or_404(user_id)
    
    # Permission checks
    if current_user.role == "student" and current_user.id != user_id:
        flash("Access denied", "danger")
        return redirect(url_for("main.dashboard"))
    
    if current_user.role == "teacher" and user.role == "admin":
        flash("You cannot edit admin accounts", "danger")
        return redirect(url_for("main.users"))
    
    if current_user.role not in ["admin", "teacher"] and current_user.id != user_id:
        flash("Access denied", "danger")
        return redirect(url_for("main.dashboard"))
    
    if request.method == "POST":
        # Students can only update limited fields
        if current_user.role == "student":
            user.username = request.form.get("username")
            password = request.form.get("password")
            if password:
                user.password = bcrypt.generate_password_hash(password).decode("utf-8")
        else:
            user.username = request.form.get("username")
            user.email = request.form.get("email")
            
            # Only admin can change roles
            if current_user.role == "admin":
                user.role = request.form.get("role")
            
            password = request.form.get("password")
            if password:
                user.password = bcrypt.generate_password_hash(password).decode("utf-8")
            
        if "image" in request.files:
            image_file = request.files["image"]
            if image_file.filename != "":
                pic_filename, pic_path = save_picture(image_file)
                user.image_file = pic_filename
                
                encoding = face_system.get_face_encoding_from_image(pic_path)
                if encoding is not None:
                    user.set_face_encoding(encoding)
                else:
                    flash("No face detected in the uploaded image! Old encoding retained if any.", "warning")

        db.session.commit()
        face_system.load_known_faces(current_app._get_current_object())
        log_activity("User Updated", f"Updated user: {user.username}")
        
        flash("User has been updated!", "success")
        
        if current_user.role == "student":
            return redirect(url_for("main.profile"))
        return redirect(url_for("main.users"))
        
    return render_template("update_user.html", title="Update User", user=user)

@main.route("/user/<int:user_id>/delete", methods=["POST"])
@login_required
@admin_required
def delete_user(user_id):
    user = User.query.get_or_404(user_id)
    
    if user.id == current_user.id:
        flash("You cannot delete yourself!", "danger")
        return redirect(url_for("main.users"))
    
    username = user.username
    db.session.delete(user)
    db.session.commit()
    
    face_system.load_known_faces(current_app._get_current_object())
    log_activity("User Deleted", f"Deleted user: {username}")
    
    flash("User has been deleted!", "success")
    return redirect(url_for("main.users"))

@main.route("/user/<int:user_id>/toggle_active", methods=["POST"])
@login_required
@admin_required
def toggle_user_active(user_id):
    """Activate/Deactivate a user account."""
    user = User.query.get_or_404(user_id)
    
    if user.id == current_user.id:
        flash("You cannot deactivate yourself!", "danger")
        return redirect(url_for("main.users"))
    
    user.is_active = not user.is_active
    db.session.commit()
    
    status = "activated" if user.is_active else "deactivated"
    log_activity("User Status Changed", f"User {user.username} {status}")
    flash(f"User {user.username} has been {status}!", "success")
    
    return redirect(url_for("main.users"))


# --- Class & Section Management Routes ---

@main.route("/classes")
@login_required
@teacher_or_admin_required
def classes_index():
    """List classes and sections.

    Admins see all classes/sections; teachers see only their assigned sections.
    """
    if current_user.role == "admin":
        classes = AcademicClass.query.order_by(AcademicClass.academic_year.desc(), AcademicClass.name).all()
        sections = Section.query.order_by(Section.class_id, Section.name).all()
    else:
        # Teacher: sections where they are primary or mapped via SectionTeacher
        teacher_section_ids = {link.section_id for link in current_user.teaching_sections}
        primary_section_ids = {s.id for s in current_user.primary_sections}
        all_ids = list(teacher_section_ids | primary_section_ids)
        sections = Section.query.filter(Section.id.in_(all_ids)).order_by(Section.class_id, Section.name).all() if all_ids else []
        class_ids = {s.class_id for s in sections}
        classes = AcademicClass.query.filter(AcademicClass.id.in_(class_ids)).order_by(AcademicClass.academic_year.desc(), AcademicClass.name).all() if class_ids else []

    return render_template("classes.html", classes=classes, sections=sections)


@main.route("/classes/new", methods=["GET", "POST"])
@login_required
@admin_required
def new_class():
    """Create a new academic class (e.g., CSE-N, 2025-2026)."""
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        academic_year = request.form.get("academic_year", "").strip()

        if not name or not academic_year:
            flash("Class name and academic year are required.", "danger")
            return render_template("class_form.html", title="New Class")

        new_cls = AcademicClass(name=name, academic_year=academic_year)
        db.session.add(new_cls)
        db.session.commit()
        flash("Class created successfully.", "success")
        return redirect(url_for("main.classes_index"))

    return render_template("class_form.html", title="New Class")


@main.route("/classes/<int:class_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def edit_class(class_id):
    cls = AcademicClass.query.get_or_404(class_id)
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        academic_year = request.form.get("academic_year", "").strip()

        if not name or not academic_year:
            flash("Class name and academic year are required.", "danger")
            return render_template("class_form.html", title="Edit Class", cls=cls)

        cls.name = name
        cls.academic_year = academic_year
        db.session.commit()
        flash("Class updated successfully.", "success")
        return redirect(url_for("main.classes_index"))

    return render_template("class_form.html", title="Edit Class", cls=cls)


@main.route("/classes/<int:class_id>/delete", methods=["POST"])
@login_required
@admin_required
def delete_class(class_id):
    cls = AcademicClass.query.get_or_404(class_id)
    db.session.delete(cls)
    db.session.commit()
    flash("Class deleted successfully.", "success")
    return redirect(url_for("main.classes_index"))


@main.route("/sections/new", methods=["GET", "POST"])
@login_required
@admin_required
def new_section():
    """Create a new section under a class and assign a primary teacher."""
    classes = AcademicClass.query.order_by(AcademicClass.academic_year.desc(), AcademicClass.name).all()
    
    # Get teachers not already assigned to another section
    assigned_teacher_ids = db.session.query(Section.primary_teacher_id).filter(
        Section.primary_teacher_id.isnot(None)
    ).all()
    assigned_ids = {t[0] for t in assigned_teacher_ids}
    
    available_teachers = User.query.filter(
        User.role == "teacher",
        ~User.id.in_(assigned_ids) if assigned_ids else True
    ).order_by(User.username).all()

    if request.method == "POST":
        class_id = request.form.get("class_id", type=int)
        name = request.form.get("name", "").strip()
        primary_teacher_id = request.form.get("primary_teacher_id", type=int)

        if not class_id or not name:
            flash("Class and section name are required.", "danger")
            return render_template("section_form.html", title="New Section", classes=classes, teachers=available_teachers)

        # Validate teacher assignment
        if primary_teacher_id:
            existing = Section.query.filter_by(primary_teacher_id=primary_teacher_id).first()
            if existing:
                flash(f"This teacher is already assigned to {existing.academic_class.name} - {existing.name}.", "danger")
                return render_template("section_form.html", title="New Section", classes=classes, teachers=available_teachers)

        section = Section(class_id=class_id, name=name, primary_teacher_id=primary_teacher_id)
        db.session.add(section)
        db.session.commit()
        flash("Section created successfully.", "success")
        return redirect(url_for("main.classes_index"))

    return render_template("section_form.html", title="New Section", classes=classes, teachers=available_teachers)


@main.route("/sections/<int:section_id>/students", methods=["GET", "POST"])
@login_required
@admin_required
def manage_section_students(section_id):
    """Assign students to a section. Each student can only be in one section."""
    section = Section.query.get_or_404(section_id)
    students = User.query.filter_by(role="student").order_by(User.username).all()

    if request.method == "POST":
        selected_ids = request.form.getlist("student_ids")
        selected_ids = {int(sid) for sid in selected_ids}

        # Remove existing links not in selected (students being removed from this section)
        existing = StudentSection.query.filter_by(section_id=section.id).all()
        for link in existing:
            if link.student_id not in selected_ids:
                db.session.delete(link)

        # Add new links - check if student is already in another section
        existing_ids = {link.student_id for link in existing}
        students_already_enrolled = []
        for sid in selected_ids:
            if sid not in existing_ids:
                # Check if student is already enrolled in another section
                existing_enrollment = StudentSection.query.filter_by(student_id=sid).first()
                if existing_enrollment:
                    student = User.query.get(sid)
                    other_section = Section.query.get(existing_enrollment.section_id)
                    students_already_enrolled.append(
                        f"{student.username} (in {other_section.academic_class.name} - {other_section.name})"
                    )
                else:
                    db.session.add(StudentSection(student_id=sid, section_id=section.id))

        db.session.commit()
        
        if students_already_enrolled:
            flash(f"Some students not added (already enrolled): {', '.join(students_already_enrolled)}", "warning")
        else:
            flash("Section students updated.", "success")
        return redirect(url_for("main.classes_index"))

    # Get enrolled students in this section
    enrolled_ids = {link.student_id for link in StudentSection.query.filter_by(section_id=section.id).all()}
    
    # Get students enrolled in OTHER sections (to show as disabled)
    students_in_other_sections = {}
    all_enrollments = StudentSection.query.filter(StudentSection.section_id != section.id).all()
    for enrollment in all_enrollments:
        other_section = Section.query.get(enrollment.section_id)
        students_in_other_sections[enrollment.student_id] = f"{other_section.academic_class.name} - {other_section.name}"
    
    return render_template(
        "section_students.html",
        section=section,
        students=students,
        enrolled_ids=enrolled_ids,
        students_in_other_sections=students_in_other_sections,
    )


@main.route("/sections/<int:section_id>/schedule", methods=["GET", "POST"])
@login_required
@teacher_or_admin_required
def manage_section_schedule(section_id):
    """Create and manage time windows for a section.

    Teachers can edit schedules only for their assigned sections.
    """
    section = Section.query.get_or_404(section_id)

    # Permission check for teachers
    if current_user.role == "teacher":
        allowed_ids = {s.id for s in current_user.primary_sections} | {link.section_id for link in current_user.teaching_sections}
        if section.id not in allowed_ids:
            flash("You are not assigned to this section.", "danger")
            return redirect(url_for("main.classes_index"))

    if request.method == "POST":
        day_of_week = request.form.get("day_of_week", type=int)
        start_time_str = request.form.get("start_time")
        end_time_str = request.form.get("end_time")
        policy = request.form.get("policy", "late")

        from datetime import datetime as _dt

        try:
            start_time = _dt.strptime(start_time_str, "%H:%M").time()
            end_time = _dt.strptime(end_time_str, "%H:%M").time()
        except Exception:
            flash("Invalid time format.", "danger")
            return redirect(url_for("main.manage_section_schedule", section_id=section.id))

        if start_time >= end_time:
            flash("Start time must be before end time.", "danger")
            return redirect(url_for("main.manage_section_schedule", section_id=section.id))

        sched = ClassSchedule(
            section_id=section.id,
            day_of_week=day_of_week,
            start_time=start_time,
            end_time=end_time,
            policy=policy,
            is_active=True,
        )
        db.session.add(sched)
        db.session.commit()
        flash("Schedule added.", "success")
        return redirect(url_for("main.manage_section_schedule", section_id=section.id))

    schedules = ClassSchedule.query.filter_by(section_id=section.id).order_by(
        ClassSchedule.day_of_week, ClassSchedule.start_time
    ).all()

    return render_template(
        "section_schedule.html",
        section=section,
        schedules=schedules,
    )


@main.route("/schedules/<int:schedule_id>/delete", methods=["POST"])
@login_required
@teacher_or_admin_required
def delete_schedule(schedule_id):
    sched = ClassSchedule.query.get_or_404(schedule_id)

    # Permission: teachers can delete only their sections' schedules
    if current_user.role == "teacher":
        allowed_ids = {s.id for s in current_user.primary_sections} | {link.section_id for link in current_user.teaching_sections}
        if sched.section_id not in allowed_ids:
            flash("You are not assigned to this section.", "danger")
            return redirect(url_for("main.classes_index"))

    section_id = sched.section_id
    db.session.delete(sched)
    db.session.commit()
    flash("Schedule deleted.", "success")
    return redirect(url_for("main.manage_section_schedule", section_id=section_id))


@main.route("/sections/<int:section_id>/teacher", methods=["GET", "POST"])
@login_required
@admin_required
def edit_section_teacher(section_id):
    """Change the primary teacher for a section."""
    section = Section.query.get_or_404(section_id)
    
    # Get teachers who are NOT already assigned to another section
    assigned_teacher_ids = db.session.query(Section.primary_teacher_id).filter(
        Section.primary_teacher_id.isnot(None),
        Section.id != section.id
    ).all()
    assigned_ids = {t[0] for t in assigned_teacher_ids}
    
    # Available teachers: not assigned to any other section
    available_teachers = User.query.filter(
        User.role == "teacher",
        ~User.id.in_(assigned_ids) if assigned_ids else True
    ).order_by(User.username).all()
    
    # Include current teacher in the list even if assigned
    current_teacher = section.primary_teacher
    
    if request.method == "POST":
        new_teacher_id = request.form.get("primary_teacher_id", type=int)
        
        # Validate: check if this teacher is already assigned to another section
        if new_teacher_id:
            existing = Section.query.filter(
                Section.primary_teacher_id == new_teacher_id,
                Section.id != section.id
            ).first()
            if existing:
                flash(f"This teacher is already assigned to {existing.academic_class.name} - {existing.name}.", "danger")
                return redirect(url_for("main.edit_section_teacher", section_id=section.id))
        
        section.primary_teacher_id = new_teacher_id
        db.session.commit()
        
        if new_teacher_id:
            teacher = User.query.get(new_teacher_id)
            flash(f"Teacher changed to {teacher.username}.", "success")
        else:
            flash("Teacher removed from section.", "success")
        
        return redirect(url_for("main.classes_index"))
    
    return render_template(
        "edit_section_teacher.html",
        section=section,
        available_teachers=available_teachers,
        current_teacher=current_teacher
    )


# --- Attendance Routes ---

@main.route("/attendance")
@login_required
def attendance():
    # Get filter parameters
    filter_date = request.args.get("date")
    filter_user = request.args.get("user_id")
    filter_role = request.args.get("role")
    filter_section = request.args.get("section_id")
    
    query = Attendance.query
    
    # Role-based filtering
    if current_user.role == "student":
        query = query.filter(Attendance.user_id == current_user.id)
    elif current_user.role == "teacher":
        # Teachers can only view student attendance
        student_ids = [u.id for u in User.query.filter_by(role="student").all()]
        query = query.filter(Attendance.user_id.in_(student_ids))
    
    # Apply additional filters
    if filter_date:
        try:
            filter_date = datetime.strptime(filter_date, "%Y-%m-%d").date()
            query = query.filter(db.func.date(Attendance.timestamp) == filter_date)
        except ValueError:
            pass
    
    if filter_user and current_user.role == "admin":
        query = query.filter(Attendance.user_id == int(filter_user))
    
    if filter_role and current_user.role == "admin":
        role_user_ids = [u.id for u in User.query.filter_by(role=filter_role).all()]
        query = query.filter(Attendance.user_id.in_(role_user_ids))

    if filter_section:
        try:
            section_id = int(filter_section)
            query = query.filter(Attendance.section_id == section_id)
        except ValueError:
            pass
    
    logs = query.order_by(Attendance.timestamp.desc()).all()
    
    # Get users for filter dropdown
    if current_user.role == "admin":
        all_users = User.query.all()
    else:
        all_users = User.query.filter_by(role="student").all()

    # Sections for filter dropdown
    if current_user.role == "admin":
        all_sections = Section.query.order_by(Section.class_id, Section.name).all()
    else:
        # Teachers: only their sections
        teacher_section_ids = {link.section_id for link in current_user.teaching_sections} | {s.id for s in current_user.primary_sections}
        all_sections = Section.query.filter(Section.id.in_(teacher_section_ids)).order_by(Section.class_id, Section.name).all() if teacher_section_ids else []
    
    return render_template("attendance.html", logs=logs, all_users=all_users, all_sections=all_sections)

@main.route("/attendance/export")
@login_required
@teacher_or_admin_required
def export_attendance():
    """Export attendance to CSV or PDF.

    Query params:
    - date=YYYY-MM-DD to filter by single date
    - month=YYYY-MM to filter by month
    - type=csv|pdf (default csv)
    - excel_safe=true to keep Excel-friendly formula wrapping (optional)
    """
    filter_date = request.args.get("date")
    filter_month = request.args.get("month")
    out_type = request.args.get("type", "csv").lower()
    excel_safe = request.args.get("excel_safe", "true").lower() in ("1", "true", "yes")

    query = Attendance.query
    
    if filter_date:
        try:
            filter_date = datetime.strptime(filter_date, "%Y-%m-%d").date()
            query = query.filter(db.func.date(Attendance.timestamp) == filter_date)
        except ValueError:
            pass
    elif filter_month:
        try:
            year, month = map(int, filter_month.split("-"))
            query = query.filter(
                db.func.extract("year", Attendance.timestamp) == year,
                db.func.extract("month", Attendance.timestamp) == month
            )
        except ValueError:
            pass
    
    logs = query.order_by(Attendance.timestamp.desc()).all()

    # Common rows (header + data)
    rows = []
    header = ["ID", "Username", "Email", "Role", "Date", "Time", "Status"]
    rows.append(header)

    for log in logs:
        user = User.query.get(log.user_id)
        if not user:
            continue

        # Format date as DD-MM-YYYY per user request
        date_formatted = log.timestamp.strftime("%d-%m-%Y")
        time_formatted = log.timestamp.strftime("%H:%M:%S")

        if excel_safe and out_type == "csv":
            # keep existing behaviour for CSV -> force Excel to treat as text
            date_cell = f'="{date_formatted}"'
            time_cell = f'="{time_formatted}"'
        else:
            date_cell = date_formatted
            time_cell = time_formatted

        rows.append([
            str(log.id),
            user.username,
            user.email,
            user.role,
            date_cell,
            time_cell,
            log.status
        ])

    if out_type in ("excel", "xlsx", "xls"):
        # Build a DataFrame and export to Excel (.xlsx)
        df_rows = []
        for r in rows[1:]:
            # r already contains stringified cells; keep date/time as strings
            df_rows.append({header[i]: r[i] for i in range(len(header))})

        df = pd.DataFrame(df_rows, columns=header)
        out = io.BytesIO()
        with pd.ExcelWriter(out, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="Attendance")
        out.seek(0)
        return Response(
            out.getvalue(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment;filename=attendance_export.xlsx"}
        )

    if out_type == "pdf":
        # Generate PDF using ReportLab
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=letter)
        elements = []
        styles = getSampleStyleSheet()

        title = Paragraph("Attendance Export", styles["Title"])
        elements.append(title)
        elements.append(Spacer(1, 12))

        # Create table data (ensure strings)
        table_data = [[str(c) for c in header]]
        for r in rows[1:]:
            table_data.append([str(c) for c in r])

        table = Table(table_data, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d5dae6")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
        ]))

        elements.append(table)
        doc.build(elements)
        pdf_value = buffer.getvalue()
        buffer.close()

        return Response(
            pdf_value,
            mimetype="application/pdf",
            headers={"Content-Disposition": "attachment;filename=attendance_export.pdf"}
        )

    # Default -> CSV
    si = StringIO()
    writer = csv.writer(si)
    for row in rows:
        writer.writerow(row)

    output = si.getvalue()
    return Response(
        output,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=attendance_export.csv"}
    )

@main.route("/attendance/analytics")
@login_required
@admin_required
def attendance_analytics():
    """View attendance analytics and trends."""
    today = date.today()
    
    # Monthly attendance data
    monthly_data = []
    for i in range(11, -1, -1):
        month_date = today - timedelta(days=i*30)
        month_start = month_date.replace(day=1)
        if month_date.month == 12:
            month_end = month_date.replace(year=month_date.year + 1, month=1, day=1)
        else:
            month_end = month_date.replace(month=month_date.month + 1, day=1)
        
        count = Attendance.query.filter(
            Attendance.timestamp >= month_start,
            Attendance.timestamp < month_end
        ).count()
        
        monthly_data.append({
            "month": month_date.strftime("%b %Y"),
            "count": count
        })
    
    # Top attendees - sorted by count desc, then by earliest first attendance (tiebreaker)
    top_attendees = db.session.query(
        User.username,
        func.count(Attendance.id).label("count"),
        func.min(Attendance.timestamp).label("first_attendance")
    ).join(Attendance).group_by(User.id).order_by(
        func.count(Attendance.id).desc(),
        func.min(Attendance.timestamp).asc()
    ).limit(10).all()
    
    # Low attendance (below 50%)
    total_days = 30
    cutoff_date = today - timedelta(days=total_days)
    
    low_attendance_users = []
    students = User.query.filter_by(role="student").all()
    for student in students:
        count = Attendance.query.filter(
            Attendance.user_id == student.id,
            Attendance.timestamp >= cutoff_date
        ).count()
        rate = round((count / total_days) * 100, 1)
        if rate < 50:
            low_attendance_users.append({
                "user": student,
                "count": count,
                "rate": rate
            })
    
    return render_template("attendance_analytics.html",
        monthly_data=monthly_data,
        top_attendees=top_attendees,
        low_attendance_users=low_attendance_users
    )


@main.route("/attendance/intelligence")
@login_required
@admin_required
def attendance_intelligence_dashboard():
    """Visual dashboard for the Attendance Intelligence Engine.

    Shows risk distribution, recent trust score trends, and anomaly alerts.
    """
    # Risk distribution (last 30 days)
    today = date.today()
    since = today - timedelta(days=30)

    base_query = AttendanceIntelligence.query.filter(AttendanceIntelligence.timestamp >= since)

    risk_counts = {
        "low": base_query.filter(AttendanceIntelligence.risk_level == "low").count(),
        "medium": base_query.filter(AttendanceIntelligence.risk_level == "medium").count(),
        "high": base_query.filter(AttendanceIntelligence.risk_level == "high").count(),
    }

    # Recent events for table (most recent 50)
    recent_events = (
        base_query
        .order_by(AttendanceIntelligence.timestamp.desc())
        .limit(50)
        .all()
    )

    # Per-user summary: latest event and average trust
    per_user = {}
    for ev in base_query.order_by(AttendanceIntelligence.timestamp.desc()).all():
        if ev.user_id not in per_user:
            per_user[ev.user_id] = {
                "user": ev.user,
                "latest": ev,
                "scores": [],
            }
        per_user[ev.user_id]["scores"].append(ev.trust_score)

    user_summaries = []
    for data in per_user.values():
        scores = data["scores"]
        avg_trust = sum(scores) / max(len(scores), 1)
        user_summaries.append({
            "user": data["user"],
            "latest": data["latest"],
            "avg_trust": round(avg_trust, 3),
        })

    # Sort by risk: high first, then medium, then low
    risk_order = {"high": 0, "medium": 1, "low": 2}
    user_summaries.sort(key=lambda u: risk_order.get(u["latest"].risk_level, 3))

    # Time series (overall trust by date)
    daily_points = (
        db.session.query(
            func.date(AttendanceIntelligence.timestamp).label("day"),
            func.avg(AttendanceIntelligence.trust_score).label("avg_trust"),
        )
        .filter(AttendanceIntelligence.timestamp >= since)
        .group_by(func.date(AttendanceIntelligence.timestamp))
        .order_by(func.date(AttendanceIntelligence.timestamp))
        .all()
    )

    trust_trend = [
        {"day": str(row.day), "avg_trust": float(row.avg_trust)}
        for row in daily_points
    ]

    return render_template(
        "attendance_intelligence.html",
        risk_counts=risk_counts,
        user_summaries=user_summaries,
        recent_events=recent_events,
        trust_trend=trust_trend,
    )

# --- Fraud Detection Routes ---

@main.route("/fraud_logs")
@login_required
@admin_required
def fraud_logs():
    # Auto-delete logs older than 24 hours
    cutoff = datetime.now() - timedelta(hours=24)
    old_logs = FraudLog.query.filter(FraudLog.timestamp < cutoff).all()
    for log in old_logs:
        try:
            file_path = os.path.join(current_app.root_path, "static/fraud_captures", log.image_file)
            if os.path.exists(file_path):
                os.remove(file_path)
        except Exception as e:
            print(f"Error deleting file {log.image_file}: {e}")
        db.session.delete(log)
    db.session.commit()
    
    # Fetch all logs
    all_logs = FraudLog.query.order_by(FraudLog.timestamp.desc()).all()
    
    # Group logs by user (or name if unknown)
    grouped_logs = defaultdict(list)
    cheat_stats = {}
    
    for log in all_logs:
        key = log.user_id if log.user_id else log.name
        grouped_logs[key].append(log)
        
        if log.user_id:
            day = log.timestamp.date()
            if log.user_id not in cheat_stats:
                cheat_stats[log.user_id] = set()
            cheat_stats[log.user_id].add(day)
    
    cheat_counts = {uid: len(days) for uid, days in cheat_stats.items()}
    users = {u.id: u for u in User.query.all()}
    
    return render_template("fraud_logs.html", 
        grouped_logs=grouped_logs, 
        cheat_counts=cheat_counts, 
        users=users
    )

@main.route("/fraud_logs/view/<string:identifier>")
@login_required
@admin_required
def view_fraud_images(identifier):
    if identifier.isdigit():
        user_id = int(identifier)
        user = User.query.get(user_id)
        if user:
            logs = FraudLog.query.filter_by(user_id=user_id).order_by(FraudLog.timestamp.desc()).all()
            title = f"Fraud Images for {user.username}"
        else:
            logs = []
            title = "User Not Found"
    else:
        name = identifier
        logs = FraudLog.query.filter_by(name=name).order_by(FraudLog.timestamp.desc()).all()
        title = f"Fraud Images for {name}"
        
    return render_template("fraud_images_gallery.html", logs=logs, title=title, identifier=identifier)

@main.route("/fraud_log/<int:log_id>/delete", methods=["POST"])
@login_required
@admin_required
def delete_fraud_log(log_id):
    log = FraudLog.query.get_or_404(log_id)
    
    try:
        file_path = os.path.join(current_app.root_path, "static/fraud_captures", log.image_file)
        if os.path.exists(file_path):
            os.remove(file_path)
    except Exception as e:
        print(f"Error deleting file {log.image_file}: {e}")
        
    db.session.delete(log)
    db.session.commit()
    
    log_activity("Fraud Log Deleted", f"Deleted fraud log ID: {log_id}")
    flash("Fraud log deleted!", "success")
    
    next_page = request.form.get("next")
    if next_page:
        return redirect(next_page)
    return redirect(url_for("main.fraud_logs"))

# --- Live Monitor & Video Feed ---

camera = None

def get_camera():
    global camera
    if camera is None:
        camera = cv2.VideoCapture(0)
    return camera

def release_camera():
    global camera
    if camera is not None:
        camera.release()
        camera = None

def gen_frames(app):
    cam = get_camera()
    while True:
        success, frame = cam.read()
        if not success:
            break
        else:
            frame, recognized_ids = face_system.detect_faces(frame, app)

            # Attendance Intelligence Engine: decide per-user based on trust score
            if recognized_ids:
                with app.app_context():
                    for user_id in recognized_ids:
                        metrics = face_system.get_last_metrics(user_id)
                        should_mark, trust_score, risk_level, anomalies = evaluate_and_decide_attendance(user_id, metrics)
                        if should_mark:
                            mark_attendance(user_id)

            ret, buffer = cv2.imencode(".jpg", frame)
            frame = buffer.tobytes()
            yield (b"--frame\r\n"
                   b"Content-Type: image/jpeg\r\n\r\n" + frame + b"\r\n")
            

@main.route("/video_feed")
@login_required
def video_feed():
    return Response(
        gen_frames(current_app._get_current_object()), 
        mimetype="multipart/x-mixed-replace; boundary=frame"
    )


@main.route('/profile_image/<path:filename>')
def profile_image(filename):
    """Serve profile image if exists, otherwise return default avatar."""
    profile_dir = os.path.join(current_app.root_path, 'static', 'profile_pics')
    # Prevent directory traversal attacks
    filename = os.path.basename(filename)
    file_path = os.path.join(profile_dir, filename)
    try:
        if os.path.exists(file_path):
            return send_from_directory(profile_dir, filename)
        # fallback to default avatar
        return send_from_directory(profile_dir, 'default_avatar.svg')
    except Exception as e:
        print(f"Error serving profile image {filename}: {e}")
        return ('', 404)

@main.route("/stop_camera", methods=["POST"])
@login_required
def stop_camera():
    release_camera()
    return jsonify({"status": "success", "message": "Camera stopped"})

@main.route("/live_monitor")
@login_required
@teacher_or_admin_required
def live_monitor():
    # Sections available to current user
    if current_user.role == "admin":
        sections = Section.query.order_by(Section.class_id, Section.name).all()
    else:
        teacher_section_ids = {link.section_id for link in current_user.teaching_sections} | {s.id for s in current_user.primary_sections}
        sections = Section.query.filter(Section.id.in_(teacher_section_ids)).order_by(Section.class_id, Section.name).all() if teacher_section_ids else []

    # Determine selected section and its window status
    selected_section_id = request.args.get("section_id", type=int)
    window_status = None
    if selected_section_id:
        from datetime import datetime as _dt

        # Lightweight reuse of the resolver for status preview
        status, _ = _resolve_attendance_status_for_time(selected_section_id, _dt.now())
        if status is None:
            message = "Attendance window is currently closed for this section."
        elif status == "Present":
            message = "Attendance window is OPEN: on-time entries will be marked."
        elif status == "Late":
            message = "Attendance window has ended: new entries will be marked Late."
        elif status == "Out of Time":
            message = "Attendance window has ended: new entries will be marked Out of Time."
        else:
            message = "Attendance status: " + status

        window_status = {"message": message}

    return render_template(
        "live_monitor.html",
        title="Live Monitor",
        sections=sections,
        window_status=window_status,
    )

# --- API Endpoints ---

@main.route("/api/stats")
@login_required
def api_stats():
    """Get real-time statistics for dashboard."""
    today = date.today()
    
    stats = {
        "total_users": User.query.count(),
        "today_attendance": Attendance.query.filter(
            db.func.date(Attendance.timestamp) == today
        ).count(),
        "today_late": Attendance.query.filter(
            db.func.date(Attendance.timestamp) == today,
            Attendance.status == "Late"
        ).count(),
        "fraud_today": FraudLog.query.filter(
            db.func.date(FraudLog.timestamp) == today
        ).count(),
        "active_users": User.query.filter_by(is_active=True).count()
    }
    
    return jsonify(stats)

@main.route("/api/recent_activities")
@login_required
def api_recent_activities():
    """Get recent activities for real-time updates."""
    activities = ActivityLog.query.order_by(ActivityLog.timestamp.desc()).limit(10).all()
    
    result = []
    for act in activities:
        result.append({
            "action": act.action,
            "details": act.details,
            "timestamp": act.timestamp.strftime("%Y-%m-%d %H:%M:%S")
        })
    
    return jsonify(result)

