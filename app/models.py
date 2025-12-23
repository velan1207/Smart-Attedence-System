from datetime import datetime, time
from app import db, login_manager
from flask_login import UserMixin
import json

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    image_file = db.Column(db.String(100), nullable=False, default="default.jpg")
    password = db.Column(db.String(60), nullable=False)
    role = db.Column(db.String(10), nullable=False, default="student")  # admin, teacher, student
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    last_login = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    
    # For Face Recognition
    face_encoding = db.Column(db.Text, nullable=True)  # Stored as JSON string
    
    # Relationships with cascade delete
    attendance = db.relationship("Attendance", backref="user", lazy=True, cascade="all, delete-orphan")
    fraud_logs = db.relationship("FraudLog", backref="user", lazy=True, cascade="all, delete-orphan")
    activity_logs = db.relationship("ActivityLog", backref="user", lazy=True, cascade="all, delete-orphan")

    # Class & Section relationships
    # Sections where this user is the primary teacher
    primary_sections = db.relationship(
        "Section", backref="primary_teacher", lazy=True,
        foreign_keys="Section.primary_teacher_id"
    )

    # Teaching assignments via association table
    teaching_sections = db.relationship(
        "SectionTeacher", backref="teacher", lazy=True,
        cascade="all, delete-orphan"
    )

    # Student to section mapping
    enrolled_sections = db.relationship(
        "StudentSection", backref="student", lazy=True,
        cascade="all, delete-orphan"
    )

    def set_face_encoding(self, encoding):
        self.face_encoding = json.dumps(encoding.tolist())

    def get_face_encoding(self):
        if self.face_encoding:
            return json.loads(self.face_encoding)
        return None

    def __repr__(self):
        return f"User('{self.username}', '{self.email}', '{self.role}')"


class Attendance(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    timestamp = db.Column(db.DateTime, nullable=False, default=datetime.now)
    status = db.Column(db.String(20), nullable=False, default="Present")
    check_in_time = db.Column(db.DateTime, nullable=True)
    check_out_time = db.Column(db.DateTime, nullable=True)
    verification_method = db.Column(db.String(20), default="face")  # face, manual

    # Optional linkage to class/section
    section_id = db.Column(db.Integer, db.ForeignKey("section.id", ondelete="SET NULL"), nullable=True)

    def __repr__(self):
        return f"Attendance('{self.user_id}', '{self.timestamp}', '{self.status}')"


class FraudLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    name = db.Column(db.String(50), nullable=False, default="Unknown")
    timestamp = db.Column(db.DateTime, nullable=False, default=datetime.now)
    fraud_type = db.Column(db.String(50), nullable=False)
    image_file = db.Column(db.String(100), nullable=False)
    severity = db.Column(db.String(20), default="medium")  # low, medium, high
    resolved = db.Column(db.Boolean, default=False)

    def __repr__(self):
        return f"FraudLog('{self.name}', '{self.fraud_type}', '{self.timestamp}')"


class ActivityLog(db.Model):
    """Logs system activities for audit trail"""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    action = db.Column(db.String(100), nullable=False)
    details = db.Column(db.Text, nullable=True)
    timestamp = db.Column(db.DateTime, nullable=False, default=datetime.now)
    ip_address = db.Column(db.String(50), nullable=True)

    def __repr__(self):
        return f"ActivityLog('{self.action}', '{self.timestamp}')"


class AcademicClass(db.Model):
    """Represents an academic class (e.g., CSE-N for 2025-2026)."""

    __tablename__ = "academic_class"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)  # e.g., CSE-N
    academic_year = db.Column(db.String(20), nullable=False)  # e.g., 2025-2026

    sections = db.relationship(
        "Section", backref="academic_class", lazy=True,
        cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"AcademicClass('{self.name}', '{self.academic_year}')"


class Section(db.Model):
    """Represents a specific section within an academic class (e.g., Section A)."""

    __tablename__ = "section"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)  # e.g., A, B
    class_id = db.Column(db.Integer, db.ForeignKey("academic_class.id", ondelete="CASCADE"), nullable=False)

    # Primary teacher responsible for this section
    primary_teacher_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)

    # Attendance records linked to this section
    attendance = db.relationship(
        "Attendance", backref="section", lazy=True,
        cascade="all, delete-orphan"
    )

    # Additional teachers via SectionTeacher association
    teacher_links = db.relationship(
        "SectionTeacher", backref="section", lazy=True,
        cascade="all, delete-orphan"
    )

    # Enrolled students via StudentSection association
    student_links = db.relationship(
        "StudentSection", backref="section", lazy=True,
        cascade="all, delete-orphan"
    )

    # Schedules (time windows) for this section
    schedules = db.relationship(
        "ClassSchedule", backref="section", lazy=True,
        cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"Section('{self.name}', class_id={self.class_id})"


class SectionTeacher(db.Model):
    """Many-to-many mapping between teachers and sections."""

    __tablename__ = "section_teacher"

    id = db.Column(db.Integer, primary_key=True)
    section_id = db.Column(db.Integer, db.ForeignKey("section.id", ondelete="CASCADE"), nullable=False)
    teacher_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    role = db.Column(db.String(20), default="teacher")  # e.g., main, assistant

    def __repr__(self):
        return f"SectionTeacher(section_id={self.section_id}, teacher_id={self.teacher_id})"


class StudentSection(db.Model):
    """Mapping of students to sections (class enrollment).
    
    Each student can only be enrolled in one section.
    """

    __tablename__ = "student_section"

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, unique=True)
    section_id = db.Column(db.Integer, db.ForeignKey("section.id", ondelete="CASCADE"), nullable=False)

    def __repr__(self):
        return f"StudentSection(student_id={self.student_id}, section_id={self.section_id})"


class ClassSchedule(db.Model):
    """Time-bound attendance windows for each section.

    Supports different days and policies (late/out_of_time/ignore).
    """

    __tablename__ = "class_schedule"

    id = db.Column(db.Integer, primary_key=True)
    section_id = db.Column(db.Integer, db.ForeignKey("section.id", ondelete="CASCADE"), nullable=False)

    # 0-6 (Monday-Sunday) to align with datetime.weekday()
    day_of_week = db.Column(db.Integer, nullable=False)
    start_time = db.Column(db.Time, nullable=False)
    end_time = db.Column(db.Time, nullable=False)

    # How to handle recognitions outside the window: late, out_of_time, ignore
    policy = db.Column(db.String(20), nullable=False, default="late")
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    def __repr__(self):
        return (
            f"ClassSchedule(section_id={self.section_id}, day={self.day_of_week}, "
            f"{self.start_time}-{self.end_time}, policy='{self.policy}')"
        )

