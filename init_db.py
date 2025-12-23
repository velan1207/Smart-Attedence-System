from app import create_app, db
from app.models import User, Attendance, FraudLog, ActivityLog

app = create_app()

with app.app_context():
    db.create_all()
    print("Database initialized successfully!")
    
    # Create default admin if not exists
    if not User.query.filter_by(role="admin").first():
        from app import bcrypt
        hashed_pw = bcrypt.generate_password_hash("admin123").decode("utf-8")
        admin = User(
            username="admin",
            email="admin@example.com",
            password=hashed_pw,
            role="admin"
        )
        db.session.add(admin)
        db.session.commit()
        print("Default admin created: email=admin@example.com, password=admin123")

