import os
import re
import sqlite3
import hmac
from urllib.parse import quote
from datetime import datetime, date, timedelta
from functools import wraps
from pathlib import Path

from flask import Flask, jsonify, request, session, send_from_directory, redirect
from werkzeug.security import generate_password_hash, check_password_hash

def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}

BASE_DIR = Path(__file__).resolve().parent
DATABASE_DIR = Path(os.environ.get("EXAMORA_DATABASE_DIR") or (BASE_DIR / "database"))
DATABASE_DIR.mkdir(parents=True, exist_ok=True)
DATABASE = DATABASE_DIR / "students.db"
ADMIN_DATABASE = DATABASE_DIR / "admin.db"
STUDENT_DATABASE = DATABASE
TEACHER_DATABASE = DATABASE_DIR / "teachers.db"
LEGACY_DATABASE = DATABASE_DIR / "examora.db"

app = Flask(__name__)
app.secret_key = os.environ.get("EXAMORA_SECRET_KEY") or "change-this-secret-before-deployment"
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_env_flag("EXAMORA_SESSION_COOKIE_SECURE", False),
)

def grade_for_score(score):
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"

def teacher_subject_for(conn, username):
    teacher = conn.execute("""
        SELECT COALESCE(NULLIF(TRIM(p.subject),''),NULLIF(TRIM(t.subject),''),'') AS subject
        FROM teachers t LEFT JOIN teacher_profiles p ON p.username=t.username
        WHERE t.username=?
    """, (username,)).fetchone()
    return teacher["subject"] if teacher else ""

def teacher_subjects_for(conn, username):
    program = teacher_program_for(conn, username)
    if not program:
        return []
    rows = conn.execute("""
        SELECT DISTINCT subject FROM curriculum
        WHERE teacher_username=?
            AND LOWER(TRIM(program))=LOWER(TRIM(?))
        ORDER BY subject COLLATE NOCASE
    """, (username, program)).fetchall()
    subjects = [row["subject"] for row in rows]
    if subjects:
        return subjects
    legacy_subject = teacher_subject_for(conn, username)
    return [legacy_subject] if legacy_subject else []

def teacher_assigned_subject(conn, username, subject):
    normalized_subject = " ".join(str(subject or "").split()).casefold()
    return next(
        (
            assigned_subject
            for assigned_subject in teacher_subjects_for(conn, username)
            if " ".join(str(assigned_subject).split()).casefold() == normalized_subject
        ),
        None,
    )

def teacher_program_for(conn, username):
    teacher = conn.execute("""
        SELECT COALESCE(NULLIF(TRIM(p.faculty),''),NULLIF(TRIM(t.faculty),''),'') AS faculty
        FROM teacher_db.teachers t
        LEFT JOIN teacher_profiles p ON p.username=t.username
        WHERE t.username=?
    """, (username,)).fetchone()
    return resolve_student_program(teacher["faculty"]) if teacher else None

def teacher_student_is_allowed(conn, username, student_id):
    program = teacher_program_for(conn, username)
    if not program:
        return False
    student = conn.execute(
        "SELECT course FROM students WHERE student_id=?", (student_id,)
    ).fetchone()
    return bool(student and student_program_for(student_id, student["course"]) == program)

def teacher_exam_condition(column, program, subjects):
    subject_condition, parameters = teacher_subject_condition(column, subjects)
    return (
        f"LOWER(TRIM(e.program))=LOWER(?) AND {subject_condition}",
        [program, *parameters],
    )

def subject_matches(subject, teacher_subject):
    normalize = lambda value: " ".join(str(value).split()).casefold()
    expected = normalize(teacher_subject)
    actual = normalize(subject)
    return bool(expected and (actual == expected or actual.startswith(expected + " ")))

def teacher_subject_condition(column, subjects):
    conditions = []
    parameters = []
    for subject in subjects:
        conditions.append(
            f"(LOWER(TRIM({column}))=LOWER(?) "
            f"OR LOWER(TRIM({column})) LIKE LOWER(?) || ' %')"
        )
        parameters.extend((subject, subject))
    return f"({' OR '.join(conditions)})", parameters

def curriculum_assignment(conn, data, program):
    teacher_username = str(data.get("teacher_username", "")).strip()
    professor_name = str(data.get("professor_name", "")).strip()
    if len(teacher_username) > 40:
        return "", "", "Teacher username is too long.", 400
    if teacher_username:
        teacher = conn.execute("""
            SELECT COALESCE(NULLIF(p.name,''),t.name) AS name,
                COALESCE(NULLIF(TRIM(p.faculty),''),NULLIF(TRIM(t.faculty),''),'') AS faculty
            FROM teachers t LEFT JOIN teacher_profiles p ON p.username=t.username
            WHERE t.username=?
        """, (teacher_username,)).fetchone()
        if not teacher:
            return "", "", "Choose an existing teacher.", 404
        if resolve_student_program(teacher["faculty"]) != program:
            return "", "", "Choose a teacher assigned to the selected faculty.", 403
        if not professor_name:
            professor_name = teacher["name"]
    if not professor_name or len(professor_name) > 150:
        return "", "", "Enter a professor name of no more than 150 characters.", 400
    return teacher_username, professor_name, "", 200

STUDENT_PROGRAMS = {
    "Informatics": ("STU", 1007),
    "Mechanics": ("STUM", 1001),
    "Public Administration": ("STUP", 1001),
    "Civil Engineering": ("STUC", 1001),
}

def available_programs():
    return list(STUDENT_PROGRAMS)

def resolve_student_program(value):
    normalized = " ".join(str(value or "").split()).casefold()
    if not normalized:
        return None
    return next((program for program in STUDENT_PROGRAMS if program.casefold() == normalized), None)

def teacher_login_credentials(name, faculty):
    program = resolve_student_program(faculty)
    if not program:
        raise ValueError("Choose one of the four available faculties.")
    normalized_name = re.sub(
        r"^prof(?:essor)?\.?\s*", "", " ".join(str(name or "").split()),
        flags=re.IGNORECASE
    )
    name_parts = re.findall(r"[a-z0-9]+", normalized_name.casefold())
    if len(name_parts) < 2:
        raise ValueError("Enter the teacher's first and last name.")
    first_name, last_name = name_parts[0], name_parts[-1]
    username = f"{STUDENT_PROGRAMS[program][0]}{first_name}"
    password = f"{first_name}.{last_name}"
    if len(username) > 40:
        raise ValueError("The generated teacher username is too long.")
    return username, password

def student_program_for(student_id, course):
    assigned_program = resolve_student_program(course)
    if assigned_program:
        return assigned_program
    normalized_id = str(student_id or "").strip()
    for program, (prefix, _) in STUDENT_PROGRAMS.items():
        if re.fullmatch(rf"{re.escape(prefix)}[0-9]+", normalized_id, re.IGNORECASE):
            return program
    return None

def student_program_subjects(conn, student_id):
    student = conn.execute(
        "SELECT course FROM students WHERE student_id=?", (student_id,)
    ).fetchone()
    if not student:
        return None
    program = student_program_for(student_id, student["course"])
    if not program:
        return ("", [])
    rows = conn.execute(
        "SELECT subject FROM curriculum WHERE LOWER(TRIM(program))=LOWER(TRIM(?))",
        (program,),
    ).fetchall()
    return program, [row["subject"] for row in rows]

def student_semester_subjects(conn, program, semester):
    rows = conn.execute(
        "SELECT subject FROM curriculum WHERE LOWER(TRIM(program))=LOWER(TRIM(?)) AND semester=?",
        (program, semester),
    ).fetchall()
    return [row["subject"] for row in rows]

def student_subject_condition(column, scope, conn):
    program, subjects = scope
    if program == "Informatics" and not subjects:
        # Preserve its legacy content while excluding subjects assigned to other faculties.
        other_programs = [name for name in STUDENT_PROGRAMS if name != "Informatics"]
        placeholders = ",".join("?" for _ in other_programs)
        other_subjects = [
            row["subject"] for row in conn.execute(
                f"SELECT DISTINCT subject FROM curriculum WHERE LOWER(TRIM(program)) IN ({placeholders})",
                [name.casefold() for name in other_programs],
            ).fetchall()
        ]
        if not other_subjects:
            return "1=1", []
        condition, parameters = teacher_subject_condition(column, other_subjects)
        return f"NOT {condition}", parameters
    if not subjects:
        return "0=1", []
    return teacher_subject_condition(column, subjects)

def student_subject_is_allowed(value, scope, conn):
    program, subjects = scope
    if program == "Informatics" and not subjects:
        other_programs = [name for name in STUDENT_PROGRAMS if name != "Informatics"]
        placeholders = ",".join("?" for _ in other_programs)
        other_subjects = [
            row["subject"] for row in conn.execute(
                f"SELECT DISTINCT subject FROM curriculum WHERE LOWER(TRIM(program)) IN ({placeholders})",
                [name.casefold() for name in other_programs],
            ).fetchall()
        ]
        return not any(subject_matches(value, subject) for subject in other_subjects)
    return any(subject_matches(value, subject) for subject in subjects)

def student_exam_is_allowed(exam, scope, semester, conn):
    program, _ = scope
    exam_program = str(exam["program"] or "").strip()
    if exam_program and exam_program.casefold() != program.casefold():
        return False
    semester_scope = (program, student_semester_subjects(conn, program, semester))
    return bool(semester_scope[1]) and student_subject_is_allowed(
        exam["name"], semester_scope, conn
    )

def student_exam_condition(scope, semester, conn):
    program, _ = scope
    subjects = student_semester_subjects(conn, program, semester)
    if not subjects:
        return "0=1", []
    subject_condition, parameters = student_subject_condition("e.name", (program, subjects), conn)
    return (
        f"(COALESCE(TRIM(e.program),'')='' OR LOWER(TRIM(e.program))=LOWER(TRIM(?))) "
        f"AND {subject_condition}",
        [program, *parameters],
    )

def generate_student_id(conn, program):
    prefix, first_number = STUDENT_PROGRAMS[program]
    pattern = re.compile(rf"{re.escape(prefix)}([0-9]+)", re.IGNORECASE)
    used_numbers = []
    for row in conn.execute("SELECT student_id FROM students").fetchall():
        match = pattern.fullmatch(str(row["student_id"] or ""))
        if match:
            used_numbers.append(int(match.group(1)))
    number = max([first_number - 1] + used_numbers) + 1
    while True:
        student_id = f"{prefix}{number}"
        exists = conn.execute(
            "SELECT 1 FROM students WHERE UPPER(student_id)=?", (student_id.upper(),)
        ).fetchone()
        if not exists:
            return student_id
        number += 1

def normalize_student_id_for_program(student_id, program):
    program_config = next(
        (config for name, config in STUDENT_PROGRAMS.items() if name.casefold() == str(program or "").strip().casefold()),
        None,
    )
    if not program_config or not re.fullmatch(
        rf"{re.escape(program_config[0])}[0-9]+", student_id, re.IGNORECASE
    ):
        return None
    return student_id.upper()

def teacher_timetable_access_filter(username, aliases, program, table_alias="t"):
    placeholders = ",".join("?" for _ in aliases)
    condition = f"""
        (
            {table_alias}.teacher COLLATE NOCASE IN ({placeholders})
            OR EXISTS (
                SELECT 1 FROM curriculum c
                WHERE c.teacher_username=?
                    AND LOWER(TRIM(c.program))=LOWER(?)
                    AND ({table_alias}.semester IS NULL OR c.semester={table_alias}.semester)
                    AND (
                        LOWER(TRIM({table_alias}.subject))=LOWER(TRIM(c.subject))
                        OR LOWER(TRIM({table_alias}.subject)) LIKE LOWER(TRIM(c.subject)) || ' %'
                    )
            )
        )
        AND (
            COALESCE(NULLIF(TRIM({table_alias}.program),''),'')=''
            OR LOWER(TRIM({table_alias}.program))=LOWER(?)
        )
    """
    return condition, [*aliases, username, program, program]

def teacher_schedule_for(conn, username, subject):
    teacher = conn.execute(
        "SELECT name FROM teachers WHERE username=?", (username,)
    ).fetchone()
    profile = conn.execute(
        "SELECT name FROM teacher_profiles WHERE username=?", (username,)
    ).fetchone()
    display_name = (
        (profile["name"] if profile and profile["name"] else "")
        or (teacher["name"] if teacher else username)
    )
    generic_aliases = {
        "teacher1": "Teacher 1",
        "thomas": "Teacher 2",
        "michael": "Teacher 3",
        "emily": "Teacher 4",
        "sarah": "Teacher 5",
    }
    aliases = list(dict.fromkeys(
        alias for alias in (display_name, username, generic_aliases.get(username, ""))
        if alias
    ))
    program = teacher_program_for(conn, username)
    if not program:
        return []
    access_condition, access_parameters = teacher_timetable_access_filter(
        username, aliases, program
    )
    return conn.execute(f"""
        SELECT day,start_time,end_time,subject,teacher,room
        FROM timetable t
        WHERE {access_condition}
          AND (
              LOWER(TRIM(t.subject))=LOWER(?)
              OR LOWER(TRIM(t.subject)) LIKE LOWER(?) || ' %'
          )
    """, (*access_parameters, subject, subject)).fetchall()

def get_db():
    conn = sqlite3.connect(DATABASE, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("ATTACH DATABASE ? AS admin_db", (str(ADMIN_DATABASE),))
    conn.execute("ATTACH DATABASE ? AS teacher_db", (str(TEACHER_DATABASE),))
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def _backup_database(source: Path, destination: Path):
    source_conn = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    backup_conn = sqlite3.connect(destination)
    try:
        source_conn.backup(backup_conn)
    finally:
        backup_conn.close()
        source_conn.close()

def _copy_table_rows(conn, source_schema, target_schema, table):
    source_columns = {
        row["name"] for row in conn.execute(
            f'PRAGMA "{source_schema}".table_info("{table}")'
        )
    }
    target_info = {
        row["name"]: row for row in conn.execute(
            f'PRAGMA "{target_schema}".table_info("{table}")'
        )
    }
    columns = sorted(source_columns & target_info.keys())
    if not columns:
        return
    column_list = ",".join(f'"{column}"' for column in columns)
    source_values = ",".join(
        f'COALESCE("{column}",{target_info[column]["dflt_value"]})'
        if target_info[column]["notnull"] and target_info[column]["dflt_value"]
        else f'"{column}"'
        for column in columns
    )
    conn.execute(
        f'INSERT INTO "{target_schema}"."{table}" ({column_list}) '
        f'SELECT {source_values} FROM "{source_schema}"."{table}" WHERE 1 '
        "ON CONFLICT DO NOTHING"
    )

def _copy_legacy_tables(conn):
    table_map = [
        ("main", "students"),
        ("teacher_db", "teachers"),
        ("admin_db", "administrators"),
        ("main", "exams"),
        ("main", "registrations"),
        ("main", "attendance"),
        ("main", "feedback"),
        ("main", "timetable"),
        ("main", "results"),
        ("main", "announcements"),
        ("main", "events"),
        ("main", "app_settings"),
        ("admin_db", "admin_audit_log"),
        ("main", "teacher_profiles"),
        ("main", "assignments"),
        ("main", "study_materials"),
        ("main", "teacher_messages"),
        ("teacher_db", "leave_requests"),
        ("main", "student_complaints"),
        ("admin_db", "teacher_attendance"),
    ]
    legacy_tables = {
        row["name"] for row in conn.execute(
            "SELECT name FROM legacy.sqlite_master WHERE type='table'"
        )
    }

    for target_schema, table in table_map:
        if table not in legacy_tables:
            continue
        _copy_table_rows(conn, "legacy", target_schema, table)

def _copy_split_database_tables(conn):
    table_map = [
        ("admin_db", "main", "exams"),
        ("admin_db", "main", "registrations"),
        ("admin_db", "main", "attendance"),
        ("admin_db", "main", "feedback"),
        ("admin_db", "main", "timetable"),
        ("admin_db", "main", "results"),
        ("admin_db", "main", "announcements"),
        ("admin_db", "main", "events"),
        ("admin_db", "main", "app_settings"),
        ("teacher_db", "main", "teacher_profiles"),
        ("teacher_db", "main", "assignments"),
        ("teacher_db", "main", "study_materials"),
    ]
    for source_schema, target_schema, table in table_map:
        _copy_table_rows(conn, source_schema, target_schema, table)

def sync_student_teacher_directory(conn, username, name, subject):
    conn.execute("""
        INSERT INTO student_teacher_directory(username,name,subject) VALUES(?,?,?)
        ON CONFLICT(username) DO UPDATE SET name=excluded.name,subject=excluded.subject
    """, (username, name, subject or ""))

def initialize_database():
    conn = get_db()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS exams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                program TEXT NOT NULL DEFAULT '',
                exam_date TEXT NOT NULL,
                exam_time TEXT NOT NULL,
                location TEXT NOT NULL,
                registration_deadline TEXT NOT NULL,
                cancellation_deadline TEXT NOT NULL,
                duration TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS registrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id TEXT NOT NULL,
                exam_code TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(student_id, exam_code),
                FOREIGN KEY(exam_code) REFERENCES exams(code) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS attendance (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                date TEXT NOT NULL,
                room TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('Present','Absent')),
                UNIQUE(student_id, subject, date)
            );
            CREATE TABLE IF NOT EXISTS admin_db.teacher_attendance (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_username TEXT NOT NULL,
                date TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('Present','Absent')),
                check_in_time TEXT NOT NULL DEFAULT '',
                check_out_time TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                approval_status TEXT NOT NULL DEFAULT 'Approved'
                    CHECK(approval_status IN ('Pending','Approved','Rejected')),
                approved_by TEXT NOT NULL DEFAULT '',
                approved_at TEXT NOT NULL DEFAULT '',
                UNIQUE(teacher_username, date)
            );
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id TEXT NOT NULL,
                rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
                comments TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS timetable (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                program TEXT NOT NULL DEFAULT '',
                semester INTEGER CHECK(semester BETWEEN 1 AND 4),
                day TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                subject TEXT NOT NULL,
                teacher TEXT NOT NULL,
                room TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admin_db.administrators (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id TEXT NOT NULL,
                exam_code TEXT NOT NULL,
                score REAL NOT NULL CHECK(score >= 0 AND score <= 100),
                grade TEXT NOT NULL,
                remarks TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(student_id, exam_code),
                FOREIGN KEY(exam_code) REFERENCES exams(code) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                audience TEXT NOT NULL DEFAULT 'everyone',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                event_date TEXT NOT NULL,
                location TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS app_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admin_db.admin_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                resource TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS students (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                email TEXT UNIQUE,
                course TEXT,
                password TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS teacher_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id TEXT NOT NULL,
                teacher_username TEXT NOT NULL,
                subject TEXT NOT NULL,
                message TEXT NOT NULL,
                reply TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                replied_at TEXT,
                FOREIGN KEY(student_id) REFERENCES students(student_id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS student_complaints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id TEXT NOT NULL,
                category TEXT NOT NULL,
                subject TEXT NOT NULL,
                message TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Open'
                    CHECK(status IN ('Open','In review','Resolved')),
                admin_reply TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(student_id) REFERENCES students(student_id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS teacher_db.teachers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                email TEXT UNIQUE,
                subject TEXT,
                faculty TEXT NOT NULL DEFAULT '',
                password TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS teacher_profiles (
                username TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                faculty TEXT NOT NULL DEFAULT '',
                notifications_enabled INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS student_teacher_directory (
                username TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                subject TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS curriculum (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                program TEXT NOT NULL,
                semester INTEGER NOT NULL CHECK(semester BETWEEN 1 AND 4),
                subject TEXT NOT NULL,
                course_code TEXT NOT NULL DEFAULT '',
                teacher_username TEXT NOT NULL DEFAULT '',
                professor_name TEXT NOT NULL DEFAULT '',
                UNIQUE(program,semester,subject)
            );
            CREATE TABLE IF NOT EXISTS assignments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_username TEXT NOT NULL,
                title TEXT NOT NULL,
                subject TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                due_date TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS study_materials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_username TEXT NOT NULL,
                title TEXT NOT NULL,
                subject TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                link TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS teacher_db.leave_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_username TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Pending'
                    CHECK(status IN ('Pending','Approved','Rejected')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)

        teacher_profile_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(teacher_profiles)")
        }
        if "faculty" not in teacher_profile_columns:
            conn.execute(
                "ALTER TABLE teacher_profiles ADD COLUMN faculty TEXT NOT NULL DEFAULT ''"
            )
        teacher_db_columns = {
            row["name"] for row in conn.execute("PRAGMA teacher_db.table_info('teachers')")
        }
        if "faculty" not in teacher_db_columns:
            conn.execute(
                "ALTER TABLE teacher_db.teachers ADD COLUMN faculty TEXT NOT NULL DEFAULT ''"
            )

        curriculum_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(curriculum)")
        }
        if "professor_name" not in curriculum_columns:
            conn.execute(
                "ALTER TABLE curriculum ADD COLUMN professor_name TEXT NOT NULL DEFAULT ''"
            )
        if "course_code" not in curriculum_columns:
            conn.execute(
                "ALTER TABLE curriculum ADD COLUMN course_code TEXT NOT NULL DEFAULT ''"
            )
        exam_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(exams)")
        }
        if "program" not in exam_columns:
            conn.execute(
                "ALTER TABLE exams ADD COLUMN program TEXT NOT NULL DEFAULT ''"
            )
        timetable_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(timetable)")
        }
        if "program" not in timetable_columns:
            conn.execute(
                "ALTER TABLE timetable ADD COLUMN program TEXT NOT NULL DEFAULT ''"
            )
        if "semester" not in timetable_columns:
            conn.execute(
                "ALTER TABLE timetable ADD COLUMN semester INTEGER "
                "CHECK(semester BETWEEN 1 AND 4)"
            )

        portal_migration = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='portal-data-to-students-v1'"
        ).fetchone()
        if not portal_migration:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _copy_split_database_tables(conn)
                conn.execute(
                    "INSERT INTO schema_migrations(version) VALUES('portal-data-to-students-v1')"
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        migration = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='role-databases-v2'"
        ).fetchone()
        if not migration and LEGACY_DATABASE.exists():
            backup = DATABASE_DIR / (
                f"examora.before-role-database-split-{datetime.now():%Y%m%d-%H%M%S-%f}.db"
            )
            _backup_database(LEGACY_DATABASE, backup)
            conn.execute("ATTACH DATABASE ? AS legacy", (str(LEGACY_DATABASE),))
            try:
                conn.execute("BEGIN IMMEDIATE")
                _copy_legacy_tables(conn)
                conn.execute(
                    "INSERT INTO schema_migrations(version) VALUES('role-databases-v2')"
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.execute("DETACH DATABASE legacy")

        conn.execute("""
            INSERT INTO student_teacher_directory(username,name,subject)
            SELECT t.username,COALESCE(NULLIF(p.name,''),t.name),
                COALESCE(NULLIF(p.subject,''),t.subject,'')
            FROM teacher_db.teachers t
            LEFT JOIN teacher_profiles p ON p.username=t.username
            WHERE 1
            ON CONFLICT(username) DO UPDATE SET
                name=excluded.name,subject=excluded.subject
        """)
        configured_username = os.environ.get("EXAMORA_TEACHER_USERNAME", "teacher1").strip()
        configured_password = os.environ.get("EXAMORA_TEACHER_PASSWORD", "teaching")
        if configured_username and configured_password:
            profile = conn.execute(
                "SELECT name,subject FROM teacher_profiles WHERE username=?",
                (configured_username,)
            ).fetchone()
            sync_student_teacher_directory(
                conn,
                configured_username,
                (profile["name"] if profile and profile["name"] else configured_username),
                profile["subject"] if profile else "",
            )

        curriculum_seed = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='masters-curriculum-v1'"
        ).fetchone()
        if not curriculum_seed:
            conn.executemany("""
                INSERT OR IGNORE INTO curriculum(
                    program,semester,subject,teacher_username,professor_name
                ) VALUES(?,?,?,?,?)
            """, [
                ("Masters", 1, "Semantics", "sarah", ""),
                ("Masters", 1, "Modelling and Simulation", "thomas", ""),
                ("Masters", 1, "Prototyping", "michael", ""),
                ("Masters", 1, "Functional Programming", "emily", ""),
                ("Masters", 2, "Data Structures", "thomas", ""),
                ("Masters", 2, "Object-Oriented Programming", "emily", ""),
                ("Masters", 2, "Database Systems", "michael", ""),
                ("Masters", 2, "Computer Networks", "sarah", ""),
                ("Masters", 3, "Operating Systems", "thomas", ""),
                ("Masters", 3, "Software Engineering", "emily", ""),
                ("Masters", 3, "Artificial Intelligence", "michael", ""),
                ("Masters", 3, "Web Technologies", "sarah", ""),
                ("Masters", 4, "Machine Learning", "thomas", ""),
                ("Masters", 4, "Cybersecurity", "emily", ""),
                ("Masters", 4, "Cloud Computing", "michael", ""),
                ("Masters", 4, "Mobile Application Development", "sarah", ""),
            ])
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('masters-curriculum-v1')"
            )

        additional_curricula_seed = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='additional-program-curricula-v1'"
        ).fetchone()
        if not additional_curricula_seed:
            conn.executemany("""
                INSERT OR IGNORE INTO curriculum(
                    program,semester,subject,teacher_username,professor_name
                ) VALUES(?,?,?,?,?)
            """, [
                ("Mechanics", 1, "Engineering Mechanics", "", "Prof. Olivia Brown"),
                ("Mechanics", 2, "Thermodynamics", "", "Prof. Daniel Wilson"),
                ("Mechanics", 3, "Fluid Mechanics", "", "Prof. Sophia Miller"),
                ("Mechanics", 4, "Machine Design", "", "Prof. James Anderson"),
                ("Public Administration", 1, "Introduction to Public Administration", "", "Prof. William Harris"),
                ("Public Administration", 2, "Public Policy", "", "Prof. Charlotte Davis"),
                ("Public Administration", 3, "Administrative Law", "", "Prof. Benjamin Clark"),
                ("Public Administration", 4, "Public Finance and Budgeting", "", "Prof. Grace Lewis"),
                ("Civil Engineering", 1, "Engineering Mathematics", "", "Prof. Henry Walker"),
                ("Civil Engineering", 2, "Structural Analysis", "", "Prof. Amelia Hall"),
                ("Civil Engineering", 3, "Geotechnical Engineering", "", "Prof. Alexander Young"),
                ("Civil Engineering", 4, "Transportation Engineering", "", "Prof. Victoria Allen"),
            ])
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('additional-program-curricula-v1')"
            )

        curriculum_refresh = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='faculty-curricula-refresh-v1'"
        ).fetchone()
        if not curriculum_refresh:
            faculty_curricula = {
                "Mechanics": [
                    (1, "Engineering Mathematics"),
                    (2, "Thermodynamics"),
                    (3, "Mechanics"),
                    (4, "Machine Design"),
                ],
                "Public Administration": [
                    (1, "Public Policy"),
                    (2, "Administrative Law"),
                    (3, "Public Management"),
                    (4, "Economics"),
                ],
                "Civil Engineering": [
                    (1, "Structural Engineering"),
                    (2, "Construction Materials"),
                    (3, "Surveying"),
                    (4, "Building Design"),
                ],
            }
            for program, subjects in faculty_curricula.items():
                existing_rows = conn.execute("""
                    SELECT id,subject FROM curriculum
                    WHERE LOWER(TRIM(program))=LOWER(TRIM(?))
                """, (program,)).fetchall()
                existing_by_subject = {
                    row["subject"]: row["id"] for row in existing_rows
                }
                desired_subjects = {subject for _, subject in subjects}
                for row in existing_rows:
                    if row["subject"] not in desired_subjects:
                        conn.execute("DELETE FROM curriculum WHERE id=?", (row["id"],))
                for semester, subject in subjects:
                    existing_id = existing_by_subject.get(subject)
                    if existing_id:
                        conn.execute(
                            "UPDATE curriculum SET semester=? WHERE id=?",
                            (semester, existing_id),
                        )
                    else:
                        conn.execute("""
                            INSERT INTO curriculum(
                                program,semester,subject,teacher_username,professor_name
                            ) VALUES(?,?,?,'','')
                        """, (program, semester, subject))
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('faculty-curricula-refresh-v1')"
            )

        informatics_curriculum = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='informatics-curriculum-v1'"
        ).fetchone()
        if not informatics_curriculum:
            courses = [
                (1, "CS101", "Semantics"),
                (1, "MA102", "Modelling and Simulation"),
                (1, "PH103", "Prototyping"),
                (1, "EE104", "Functional Programming"),
                (2, "INF201", "Data Structures and Algorithms"),
                (2, "INF202", "Object-Oriented Programming"),
                (2, "INF203", "Database Management Systems"),
                (2, "INF204", "Computer Networks"),
                (3, "INF301", "Operating Systems"),
                (3, "INF302", "Software Engineering"),
                (3, "INF303", "Artificial Intelligence"),
                (3, "INF304", "Web Application Development"),
                (4, "INF401", "Machine Learning"),
                (4, "INF402", "Cybersecurity"),
                (4, "INF403", "Cloud Computing"),
                (4, "INF404", "Mobile Application Development"),
            ]
            conn.executemany("""
                INSERT INTO curriculum(
                    program,semester,subject,course_code,teacher_username,professor_name
                ) VALUES('Informatics',?,?,?,'','')
                ON CONFLICT(program,semester,subject)
                DO UPDATE SET course_code=excluded.course_code
            """, [(semester, subject, code) for semester, code, subject in courses])
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('informatics-curriculum-v1')"
            )

        informatics_teachers = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='informatics-teacher-assignments-v1'"
        ).fetchone()
        if not informatics_teachers:
            assignments = [
                ("CS101", "Semantics", "sarah", "prof.sarah williams"),
                ("MA102", "Modelling and Simulation", "thomas", "prof.david thomas"),
                ("PH103", "Prototyping", "michael", "prof.michael joseph"),
                ("EE104", "Functional Programming", "emily", "prof.emily johnson"),
            ]
            for course_code, subject, username, professor_name in assignments:
                conn.execute("""
                    UPDATE curriculum
                    SET teacher_username=?,professor_name=?
                    WHERE program='Informatics' AND course_code=?
                """, (username, professor_name, course_code))
                conn.execute("""
                    UPDATE timetable SET teacher=?
                    WHERE LOWER(TRIM(subject))=LOWER(?)
                """, (professor_name, subject))
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('informatics-teacher-assignments-v1')"
            )

        informatics_semester_teachers = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE version='informatics-teacher-assignments-sem234-v1'"
        ).fetchone()
        if not informatics_semester_teachers:
            assignments = [
                ("INF201", "Data Structures and Algorithms", "sarah", "prof.sarah williams"),
                ("INF202", "Object-Oriented Programming", "thomas", "prof.david thomas"),
                ("INF203", "Database Management Systems", "michael", "prof.michael joseph"),
                ("INF204", "Computer Networks", "emily", "prof.emily johnson"),
                ("INF301", "Operating Systems", "sarah", "prof.sarah williams"),
                ("INF302", "Software Engineering", "thomas", "prof.david thomas"),
                ("INF303", "Artificial Intelligence", "michael", "prof.michael joseph"),
                ("INF304", "Web Application Development", "emily", "prof.emily johnson"),
                ("INF401", "Machine Learning", "sarah", "prof.sarah williams"),
                ("INF402", "Cybersecurity", "thomas", "prof.david thomas"),
                ("INF403", "Cloud Computing", "michael", "prof.michael joseph"),
                ("INF404", "Mobile Application Development", "emily", "prof.emily johnson"),
            ]
            for course_code, subject, username, professor_name in assignments:
                conn.execute("""
                    UPDATE curriculum
                    SET teacher_username=?,professor_name=?
                    WHERE program='Informatics' AND course_code=?
                """, (username, professor_name, course_code))
                conn.execute("""
                    UPDATE timetable SET teacher=?
                    WHERE LOWER(TRIM(subject))=LOWER(?)
                """, (professor_name, subject))
            conn.execute(
                "INSERT INTO schema_migrations(version) "
                "VALUES('informatics-teacher-assignments-sem234-v1')"
            )

        informatics_semester1_codes = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE version='informatics-semester1-course-codes-v1'"
        ).fetchone()
        if not informatics_semester1_codes:
            course_codes = [
                ("INF101", "Semantics"),
                ("INF102", "Modelling and Simulation"),
                ("INF103", "Prototyping"),
                ("INF104", "Functional Programming"),
            ]
            for course_code, subject in course_codes:
                conn.execute("""
                    UPDATE curriculum SET course_code=?
                    WHERE program='Informatics' AND semester=1 AND subject=?
                """, (course_code, subject))
            conn.execute(
                "INSERT INTO schema_migrations(version) "
                "VALUES('informatics-semester1-course-codes-v1')"
            )

        mechanics_curriculum = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE version='mechanics-curriculum-complete-v1'"
        ).fetchone()
        if not mechanics_curriculum:
            courses = [
                (1, "MEC101", "Engineering Mathematics", "Prof. Daniel Wilson"),
                (1, "MEC102", "Engineering Physics", "Prof. Robert Clark"),
                (1, "MEC103", "Introduction to Mechanical Engineering", "Prof. James Anderson"),
                (1, "MEC104", "Computer-Aided Engineering Drawing", "Prof. William Harris"),
                (2, "MEC201", "Engineering Mechanics", "Prof. Daniel Wilson"),
                (2, "MEC202", "Thermodynamics", "Prof. Robert Clark"),
                (2, "MEC203", "Material Science", "Prof. James Anderson"),
                (2, "MEC204", "Technical Drawing", "Prof. William Harris"),
                (3, "MEC301", "Fluid Mechanics", "Prof. Daniel Wilson"),
                (3, "MEC302", "Strength of Materials", "Prof. Robert Clark"),
                (3, "MEC303", "Machine Design", "Prof. James Anderson"),
                (3, "MEC304", "Manufacturing Technology", "Prof. William Harris"),
                (4, "MEC401", "Heat Transfer", "Prof. Daniel Wilson"),
                (4, "MEC402", "Dynamics of Machinery", "Prof. Robert Clark"),
                (4, "MEC403", "Mechanical Measurements", "Prof. James Anderson"),
                (4, "MEC404", "Applied Mechanics", "Prof. William Harris"),
            ]
            desired_courses = {(semester, subject) for semester, _, subject, _ in courses}
            existing_courses = conn.execute("""
                SELECT id,semester,subject FROM curriculum
                WHERE LOWER(TRIM(program))='mechanics'
            """).fetchall()
            for row in existing_courses:
                if (row["semester"], row["subject"]) not in desired_courses:
                    conn.execute("DELETE FROM curriculum WHERE id=?", (row["id"],))
            conn.executemany("""
                INSERT INTO curriculum(
                    program,semester,course_code,subject,teacher_username,professor_name
                ) VALUES('Mechanics',?,?,?,'',?)
                ON CONFLICT(program,semester,subject) DO UPDATE SET
                    course_code=excluded.course_code,
                    teacher_username=excluded.teacher_username,
                    professor_name=excluded.professor_name
            """, [(semester, code, subject, professor)
                  for semester, code, subject, professor in courses])
            conn.execute(
                "INSERT INTO schema_migrations(version) "
                "VALUES('mechanics-curriculum-complete-v1')"
            )

        additional_curricula = {
            "public-administration-curriculum-complete-v1": (
                "Public Administration",
                [
                    (1, "PAD101", "Introduction to Public Administration", "Prof. Michael Thompson"),
                    (1, "PAD102", "Principles of Political Science", "Prof. David Anderson"),
                    (1, "PAD103", "Administrative Theory", "Prof. Christopher Martin"),
                    (1, "PAD104", "Fundamentals of Economics", "Prof. Steven Wilson"),
                    (2, "PAD201", "Public Policy", "Prof. Michael Thompson"),
                    (2, "PAD202", "Constitutional Law", "Prof. David Anderson"),
                    (2, "PAD203", "Human Resource Management", "Prof. Christopher Martin"),
                    (2, "PAD204", "Public Finance", "Prof. Steven Wilson"),
                    (3, "PAD301", "Local Government Administration", "Prof. Michael Thompson"),
                    (3, "PAD302", "Administrative Law", "Prof. David Anderson"),
                    (3, "PAD303", "Public Sector Management", "Prof. Christopher Martin"),
                    (3, "PAD304", "Research Methodology", "Prof. Steven Wilson"),
                    (4, "PAD401", "International Administration", "Prof. Michael Thompson"),
                    (4, "PAD402", "Governance and Ethics", "Prof. David Anderson"),
                    (4, "PAD403", "Development Administration", "Prof. Christopher Martin"),
                    (4, "PAD404", "Strategic Public Management", "Prof. Steven Wilson"),
                ],
            ),
            "civil-engineering-curriculum-complete-v1": (
                "Civil Engineering",
                [
                    (1, "CIV101", "Engineering Mathematics", "Prof. Alexander Johnson"),
                    (1, "CIV102", "Engineering Physics", "Prof. Benjamin Harris"),
                    (1, "CIV103", "Building Materials", "Prof. Samuel Davis"),
                    (1, "CIV104", "Engineering Drawing", "Prof. Matthew Clark"),
                    (2, "CIV201", "Structural Analysis", "Prof. Alexander Johnson"),
                    (2, "CIV202", "Surveying", "Prof. Benjamin Harris"),
                    (2, "CIV203", "Construction Technology", "Prof. Samuel Davis"),
                    (2, "CIV204", "Fluid Mechanics", "Prof. Matthew Clark"),
                    (3, "CIV301", "Reinforced Concrete Design", "Prof. Alexander Johnson"),
                    (3, "CIV302", "Geotechnical Engineering", "Prof. Benjamin Harris"),
                    (3, "CIV303", "Transportation Engineering", "Prof. Samuel Davis"),
                    (3, "CIV304", "Environmental Engineering", "Prof. Matthew Clark"),
                    (4, "CIV401", "Steel Structure Design", "Prof. Alexander Johnson"),
                    (4, "CIV402", "Foundation Engineering", "Prof. Benjamin Harris"),
                    (4, "CIV403", "Highway Engineering", "Prof. Samuel Davis"),
                    (4, "CIV404", "Water Resources Engineering", "Prof. Matthew Clark"),
                ],
            ),
        }
        for version, (program, courses) in additional_curricula.items():
            if conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version=?", (version,)
            ).fetchone():
                continue
            desired_courses = {(semester, subject) for semester, _, subject, _ in courses}
            existing_courses = conn.execute("""
                SELECT id,semester,subject FROM curriculum
                WHERE LOWER(TRIM(program))=LOWER(TRIM(?))
            """, (program,)).fetchall()
            for row in existing_courses:
                if (row["semester"], row["subject"]) not in desired_courses:
                    conn.execute("DELETE FROM curriculum WHERE id=?", (row["id"],))
            conn.executemany("""
                INSERT INTO curriculum(
                    program,semester,course_code,subject,teacher_username,professor_name
                ) VALUES(?,?,?,?, '', ?)
                ON CONFLICT(program,semester,subject) DO UPDATE SET
                    course_code=excluded.course_code,
                    teacher_username=excluded.teacher_username,
                    professor_name=excluded.professor_name
            """, [
                (program, semester, code, subject, professor)
                for semester, code, subject, professor in courses
            ])
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES(?)", (version,)
            )

        teacher_faculty_migration = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE version='teacher-faculty-from-curriculum-v2'"
        ).fetchone()
        if not teacher_faculty_migration:
            assigned_teachers = conn.execute("""
                SELECT c.teacher_username,MIN(c.program) AS program
                FROM curriculum c
                JOIN teacher_db.teachers t ON t.username=c.teacher_username
                WHERE TRIM(c.teacher_username)<>''
                    AND LOWER(TRIM(c.program))<>'masters'
                GROUP BY c.teacher_username
                HAVING COUNT(DISTINCT LOWER(TRIM(c.program)))=1
            """).fetchall()
            for row in assigned_teachers:
                conn.execute("""
                    UPDATE teacher_db.teachers SET faculty=?
                    WHERE username=? AND COALESCE(TRIM(faculty),'')=''
                """, (row["program"], row["teacher_username"]))
                conn.execute("""
                    UPDATE teacher_profiles SET faculty=?
                    WHERE username=? AND COALESCE(TRIM(faculty),'')=''
                """, (row["program"], row["teacher_username"]))
            conn.execute(
                "INSERT INTO schema_migrations(version) "
                "VALUES('teacher-faculty-from-curriculum-v2')"
            )

        teacher_accounts_migration = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE version='faculty-teacher-accounts-v1'"
        ).fetchone()
        if not teacher_accounts_migration:
            teacher_courses = conn.execute("""
                SELECT id,program,subject,teacher_username,professor_name
                FROM curriculum
                WHERE program IN (?, ?, ?, ?)
                ORDER BY program,semester,course_code
            """, available_programs()).fetchall()
            instructors = {}
            existing_informatics_usernames = {
                "sarah williams": "sarah",
                "david thomas": "thomas",
                "michael joseph": "michael",
                "emily johnson": "emily",
            }
            for course in teacher_courses:
                professor_name = str(course["professor_name"] or "").strip()
                if not professor_name:
                    continue
                name_without_title = re.sub(
                    r"^prof(?:essor)?\.?\s*", "", professor_name, flags=re.IGNORECASE
                )
                name_without_title = " ".join(name_without_title.split()).title()
                full_name = f"Prof. {name_without_title}"
                identity = name_without_title.casefold()
                group_key = (course["program"], identity)
                instructor = instructors.get(group_key)
                if instructor is None:
                    username = existing_informatics_usernames.get(identity, "")
                    if not username:
                        username = re.sub(
                            r"[^a-z0-9]+", ".", name_without_title.casefold()
                        ).strip(".")
                    instructor = {
                        "username": course["teacher_username"] or username,
                        "name": full_name,
                        "program": course["program"],
                        "subject": course["subject"],
                        "courses": [],
                    }
                    instructors[group_key] = instructor
                instructor["courses"].append(course)

            for instructor in instructors.values():
                username = instructor["username"]
                existing_account = conn.execute(
                    "SELECT name,email FROM teacher_db.teachers WHERE username=?",
                    (username,)
                ).fetchone()
                email = existing_account["email"] if existing_account else None
                password_hash = generate_password_hash(instructor["name"])
                if existing_account:
                    existing_name = re.sub(
                        r"^prof(?:essor)?\.?\s*", "", existing_account["name"],
                        flags=re.IGNORECASE
                    )
                    if " ".join(existing_name.split()).casefold() != instructor["name"].removeprefix("Prof. ").casefold():
                        raise ValueError(
                            f"Teacher username '{username}' is already assigned to another instructor."
                        )
                    conn.execute("""
                        UPDATE teacher_db.teachers
                        SET name=?,subject=?,faculty=?,password=?
                        WHERE username=?
                    """, (
                        instructor["name"], instructor["subject"],
                        instructor["program"], password_hash, username
                    ))
                else:
                    conn.execute("""
                        INSERT INTO teacher_db.teachers(
                            username,name,email,subject,faculty,password
                        ) VALUES(?,?,NULL,?,?,?)
                    """, (
                        username, instructor["name"], instructor["subject"],
                        instructor["program"], password_hash
                    ))
                profile = conn.execute(
                    "SELECT email,notifications_enabled FROM teacher_profiles WHERE username=?",
                    (username,)
                ).fetchone()
                conn.execute("""
                    INSERT INTO teacher_profiles(
                        username,name,email,subject,faculty,notifications_enabled
                    ) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(username) DO UPDATE SET
                        name=excluded.name,subject=excluded.subject,
                        faculty=excluded.faculty
                """, (
                    username, instructor["name"],
                    profile["email"] if profile else (email or ""),
                    instructor["subject"], instructor["program"],
                    profile["notifications_enabled"] if profile else 1
                ))
                sync_student_teacher_directory(
                    conn, username, instructor["name"], instructor["subject"]
                )
                for course in instructor["courses"]:
                    conn.execute("""
                        UPDATE curriculum SET teacher_username=?,professor_name=?
                        WHERE id=?
                    """, (username, instructor["name"], course["id"]))
            conn.execute(
                "INSERT INTO schema_migrations(version) "
                "VALUES('faculty-teacher-accounts-v1')"
            )

        teacher_login_migration = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE version='faculty-teacher-login-pattern-v1'"
        ).fetchone()
        if not teacher_login_migration:
            teacher_rows = conn.execute(
                "SELECT username,name,faculty FROM teacher_db.teachers"
            ).fetchall()
            login_updates = []
            for teacher in teacher_rows:
                if not resolve_student_program(teacher["faculty"]):
                    continue
                username, password = teacher_login_credentials(
                    teacher["name"], teacher["faculty"]
                )
                login_updates.append(
                    (teacher["username"], username, password)
                )
            target_names = [new.casefold() for _, new, _ in login_updates]
            source_names = {old.casefold() for old, _, _ in login_updates}
            if len(target_names) != len(set(target_names)):
                raise ValueError("Teacher login pattern would create duplicate usernames.")
            if any(new.casefold() in source_names and new.casefold() != old.casefold()
                   for old, new, _ in login_updates):
                raise ValueError("Teacher login pattern conflicts with an existing username.")
            for schema, table in (
                ("teacher_db", "teachers"),
                ("main", "teacher_profiles"),
                ("main", "student_teacher_directory"),
            ):
                for _, username, _ in login_updates:
                    conflict = conn.execute(
                        f"SELECT username FROM {schema}.{table} "
                        "WHERE LOWER(username)=LOWER(?)",
                        (username,),
                    ).fetchone()
                    if conflict and conflict["username"].casefold() not in source_names:
                        raise ValueError(
                            f"Teacher login username '{username}' is already in use."
                        )

            for old_username, username, password in login_updates:
                for schema, table in (
                    ("main", "curriculum"),
                    ("main", "assignments"),
                    ("main", "study_materials"),
                    ("main", "teacher_messages"),
                    ("main", "teacher_attendance"),
                    ("teacher_db", "assignments"),
                    ("teacher_db", "study_materials"),
                    ("teacher_db", "leave_requests"),
                    ("admin_db", "teacher_attendance"),
                ):
                    if not conn.execute(
                        f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone():
                        continue
                    conn.execute(
                        f"UPDATE {schema}.{table} SET teacher_username=? "
                        "WHERE teacher_username=?",
                        (username, old_username),
                    )
                conn.execute(
                    "UPDATE main.teacher_profiles SET username=? WHERE username=?",
                    (username, old_username),
                )
                conn.execute(
                    "UPDATE main.student_teacher_directory SET username=? WHERE username=?",
                    (username, old_username),
                )
                conn.execute("""
                    UPDATE teacher_db.teachers SET username=?,password=?
                    WHERE username=?
                """, (username, generate_password_hash(password), old_username))
            conn.execute(
                "INSERT INTO schema_migrations(version) "
                "VALUES('faculty-teacher-login-pattern-v1')"
            )

        conn.executemany("""
            INSERT OR IGNORE INTO app_settings(setting_key,setting_value) VALUES(?,?)
        """, [
            ("institution_name", "EXAMORA"),
            ("academic_year", str(date.today().year)),
            ("support_email", ""),
        ])

        today = date.today()
        def add_days(days):
            return (today + timedelta(days=days)).isoformat()

        default_exams = [
            ("INF101", "semantics", add_days(14), "09:00", "Hall A", add_days(7), add_days(12), "3 hours"),
            ("INF102", "modelling and simulation", add_days(21), "14:00", "Hall B", add_days(14), add_days(19), "2 hours"),
            ("INF103", "prototyping", add_days(28), "09:00", "Hall C", add_days(21), add_days(26), "2 hours"),
            ("INF104", "functional programming", add_days(35), "11:00", "Hall A", add_days(28), add_days(33), "2 hours"),
        ]
        conn.executemany("""
            INSERT OR IGNORE INTO exams
            (code,name,exam_date,exam_time,location,registration_deadline,cancellation_deadline,duration)
            VALUES (?,?,?,?,?,?,?,?)
        """, default_exams)

        renewed_seed_dates = conn.execute(
            "SELECT 1 FROM app_settings WHERE setting_key='seed_exam_dates_renewed_v1'"
        ).fetchone()
        if not renewed_seed_dates:
            old_seed_values = [
                ("CS101", "INF101", "semantics", "2026-11-12", "2026-11-05", "2026-11-10"),
                ("MA102", "INF102", "modelling and simulation", "2026-11-16", "2026-11-09", "2026-11-14"),
                ("PH103", "INF103", "prototyping", "2026-11-19", "2026-11-12", "2026-11-17"),
                ("EE104", "INF104", "functional programming", "2026-11-23", "2026-11-16", "2026-11-21"),
            ]
            for legacy_code, code, name, exam_date, reg_deadline, cancel_deadline in old_seed_values:
                current = dict(conn.execute(
                    "SELECT code,name,exam_date,registration_deadline,cancellation_deadline FROM exams WHERE code=?",
                    (legacy_code,)
                ).fetchone() or {})
                if (current.get("name") == name
                        and current.get("exam_date") == exam_date
                        and current.get("registration_deadline") == reg_deadline
                        and current.get("cancellation_deadline") == cancel_deadline):
                    replacement = next(exam for exam in default_exams if exam[0] == code)
                    conn.execute("""
                        UPDATE exams
                        SET exam_date=?, registration_deadline=?, cancellation_deadline=?
                        WHERE code=?
                    """, (replacement[2], replacement[5], replacement[6], legacy_code))
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(setting_key,setting_value) VALUES(?,?)",
                ("seed_exam_dates_renewed_v1", "1")
            )

        exam_code_migration = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE version='informatics-exam-course-codes-v1'"
        ).fetchone()
        if not exam_code_migration:
            legacy_codes = [
                ("CS101", "INF101"),
                ("MA102", "INF102"),
                ("PH103", "INF103"),
                ("EE104", "INF104"),
            ]
            for legacy_code, course_code in legacy_codes:
                legacy_exam = conn.execute(
                    "SELECT name,exam_date,exam_time,location,registration_deadline,"
                    "cancellation_deadline,duration FROM exams WHERE code=?",
                    (legacy_code,)
                ).fetchone()
                if not legacy_exam:
                    continue
                conn.execute("""
                    INSERT OR IGNORE INTO exams(
                        code,name,exam_date,exam_time,location,registration_deadline,
                        cancellation_deadline,duration
                    ) VALUES(?,?,?,?,?,?,?,?)
                """, (course_code, *legacy_exam))
                conn.execute("""
                    INSERT OR IGNORE INTO registrations(student_id,exam_code,created_at)
                    SELECT student_id,?,created_at FROM registrations WHERE exam_code=?
                """, (course_code, legacy_code))
                conn.execute("""
                    INSERT OR IGNORE INTO results(
                        student_id,exam_code,score,grade,remarks,updated_at
                    )
                    SELECT student_id,?,score,grade,remarks,updated_at
                    FROM results WHERE exam_code=?
                """, (course_code, legacy_code))
                conn.execute("DELETE FROM registrations WHERE exam_code=?", (legacy_code,))
                conn.execute("DELETE FROM results WHERE exam_code=?", (legacy_code,))
                conn.execute("DELETE FROM exams WHERE code=?", (legacy_code,))
            conn.execute(
                "INSERT INTO schema_migrations(version) "
                "VALUES('informatics-exam-course-codes-v1')"
            )

        exam_program_migration = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='exam-program-v1'"
        ).fetchone()
        if not exam_program_migration:
            unassigned_exams = conn.execute(
                "SELECT code,name FROM exams WHERE COALESCE(TRIM(program),'')=''"
            ).fetchall()
            for exam in unassigned_exams:
                matching_programs = conn.execute("""
                    SELECT DISTINCT program FROM curriculum
                    WHERE LOWER(TRIM(program))<>'masters'
                      AND (
                        (TRIM(course_code)<>'' AND LOWER(TRIM(course_code))=LOWER(TRIM(?)))
                        OR LOWER(TRIM(subject))=LOWER(TRIM(?))
                      )
                """, (exam["code"], exam["name"])).fetchall()
                if len(matching_programs) == 1:
                    conn.execute(
                        "UPDATE exams SET program=? WHERE code=?",
                        (matching_programs[0]["program"], exam["code"]),
                    )
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('exam-program-v1')"
            )

        faculty_exam_schedule = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE version='faculty-exam-schedules-dec-2026-v1'"
        ).fetchone()
        if not faculty_exam_schedule:
            faculty_exams = [
                ("MEC101", "Engineering Mathematics", "Mechanics", "2026-12-14", "09:00", "Hall A", "2026-12-07", "2026-12-12", "2 hours"),
                ("MEC102", "Engineering Physics", "Mechanics", "2026-12-21", "14:00", "Hall B", "2026-12-14", "2026-12-19", "2 hours"),
                ("MEC103", "Introduction to Mechanical Engineering", "Mechanics", "2026-12-28", "09:00", "Hall C", "2026-12-21", "2026-12-26", "2 hours"),
                ("MEC104", "Computer-Aided Engineering Drawing", "Mechanics", "2027-01-04", "11:00", "Hall D", "2026-12-28", "2027-01-02", "2 hours"),
                ("PAD101", "Introduction to Public Administration", "Public Administration", "2026-12-15", "09:00", "Hall B", "2026-12-08", "2026-12-13", "2 hours"),
                ("PAD102", "Principles of Political Science", "Public Administration", "2026-12-22", "14:00", "Hall C", "2026-12-15", "2026-12-20", "2 hours"),
                ("PAD103", "Administrative Theory", "Public Administration", "2026-12-29", "09:00", "Hall D", "2026-12-22", "2026-12-27", "2 hours"),
                ("PAD104", "Fundamentals of Economics", "Public Administration", "2027-01-05", "11:00", "Hall A", "2026-12-29", "2027-01-03", "2 hours"),
                ("CIV101", "Engineering Mathematics", "Civil Engineering", "2026-12-16", "09:00", "Hall C", "2026-12-09", "2026-12-14", "2 hours"),
                ("CIV102", "Engineering Physics", "Civil Engineering", "2026-12-23", "14:00", "Hall D", "2026-12-16", "2026-12-21", "2 hours"),
                ("CIV103", "Building Materials", "Civil Engineering", "2026-12-30", "09:00", "Hall A", "2026-12-23", "2026-12-28", "2 hours"),
                ("CIV104", "Engineering Drawing", "Civil Engineering", "2027-01-06", "11:00", "Hall B", "2026-12-30", "2027-01-04", "2 hours"),
            ]
            conn.executemany("""
                INSERT OR IGNORE INTO exams(
                    code,name,program,exam_date,exam_time,location,
                    registration_deadline,cancellation_deadline,duration
                ) VALUES(?,?,?,?,?,?,?,?,?)
            """, faculty_exams)
            conn.execute(
                "INSERT INTO schema_migrations(version) "
                "VALUES('faculty-exam-schedules-dec-2026-v1')"
            )

        default_timetable = [
            ("Monday","09:00","10:30","Semantics","prof.sarah williams","Hall A"),
            ("Monday","11:00","12:30","Prototyping","prof.michael joseph","Lab 1"),
            ("Tuesday","10:00","11:30","Modelling and Simulation","prof.david thomas","Hall B"),
            ("Wednesday","09:00","10:30","Prototyping","prof.michael joseph","Lab 1"),
            ("Thursday","11:00","12:30","Functional Programming","prof.emily johnson","Lab 2"),
            ("Friday","13:00","14:30","Semantics","prof.sarah williams","Hall A"),
        ]
        if conn.execute("SELECT COUNT(*) FROM timetable").fetchone()[0] == 0:
            conn.executemany("""
                INSERT INTO timetable(
                    program,semester,day,start_time,end_time,subject,teacher,room
                ) VALUES('Informatics',1,?,?,?,?,?,?)
            """, default_timetable)

        timetable_scope_migration = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='timetable-faculty-scopes-v1'"
        ).fetchone()
        if not timetable_scope_migration:
            conn.execute("""
                UPDATE timetable
                SET program='Informatics',semester=1
                WHERE COALESCE(NULLIF(TRIM(program),''),'')=''
                    AND LOWER(TRIM(subject)) IN (
                        SELECT LOWER(TRIM(subject)) FROM curriculum
                        WHERE LOWER(TRIM(program))='informatics' AND semester=1
                    )
            """)
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('timetable-faculty-scopes-v1')"
            )
        result_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(results)").fetchall()
        }
        if "credit_points" in result_columns:
            conn.execute("ALTER TABLE results DROP COLUMN credit_points")
        teacher_attendance_upgrade = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='teacher-attendance-advanced-v1'"
        ).fetchone()
        if not teacher_attendance_upgrade:
            attendance_columns = {
                row["name"] for row in conn.execute(
                    "PRAGMA admin_db.table_info(teacher_attendance)"
                ).fetchall()
            }
            if "check_in_time" not in attendance_columns:
                conn.execute("""
                    ALTER TABLE admin_db.teacher_attendance
                    ADD COLUMN check_in_time TEXT NOT NULL DEFAULT ''
                """)
            if "check_out_time" not in attendance_columns:
                conn.execute("""
                    ALTER TABLE admin_db.teacher_attendance
                    ADD COLUMN check_out_time TEXT NOT NULL DEFAULT ''
                """)
            if "note" not in attendance_columns:
                conn.execute("""
                    ALTER TABLE admin_db.teacher_attendance
                    ADD COLUMN note TEXT NOT NULL DEFAULT ''
                """)
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('teacher-attendance-advanced-v1')"
            )
        teacher_attendance_approval_migration = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='teacher-attendance-approval-v1'"
        ).fetchone()
        if not teacher_attendance_approval_migration:
            approval_columns = {
                row["name"] for row in conn.execute(
                    "PRAGMA admin_db.table_info(teacher_attendance)"
                ).fetchall()
            }
            if "approval_status" not in approval_columns:
                conn.execute("""
                    ALTER TABLE admin_db.teacher_attendance
                    ADD COLUMN approval_status TEXT NOT NULL DEFAULT 'Approved'
                """)
            if "approved_by" not in approval_columns:
                conn.execute("""
                    ALTER TABLE admin_db.teacher_attendance
                    ADD COLUMN approved_by TEXT NOT NULL DEFAULT ''
                """)
            if "approved_at" not in approval_columns:
                conn.execute("""
                    ALTER TABLE admin_db.teacher_attendance
                    ADD COLUMN approved_at TEXT NOT NULL DEFAULT ''
                """)
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES('teacher-attendance-approval-v1')"
            )
        conn.commit()
    finally:
        conn.close()

def delete_student_records(conn, student_id):
    for table in ("registrations", "attendance", "feedback", "results"):
        conn.execute(f"DELETE FROM {table} WHERE student_id=?", (student_id,))
    conn.execute("DELETE FROM students WHERE student_id=?", (student_id,))

def delete_teacher_records(conn, username):
    for table in ("assignments", "study_materials", "leave_requests"):
        conn.execute(f"DELETE FROM {table} WHERE teacher_username=?", (username,))
    conn.execute("DELETE FROM curriculum WHERE teacher_username=?", (username,))
    conn.execute("DELETE FROM admin_db.teacher_attendance WHERE teacher_username=?", (username,))
    conn.execute("DELETE FROM teacher_profiles WHERE username=?", (username,))
    conn.execute("DELETE FROM student_teacher_directory WHERE username=?", (username,))
    conn.execute("DELETE FROM teacher_messages WHERE teacher_username=?", (username,))
    conn.execute("DELETE FROM teachers WHERE username=?", (username,))

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("student_id"):
            if request.path.startswith("/api/"):
                return jsonify(success=False, message="Please log in first."), 401
            target = request.full_path[:-1] if request.full_path.endswith("?") else request.full_path
            return redirect(f"/login?next={quote(target, safe='')}")
        return fn(*args, **kwargs)
    return wrapper

def teacher_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if session.get("role") != "teacher":
            if request.path.startswith("/api/"):
                status = 403 if session.get("role") else 401
                return json_error("Teacher access required.", status)
            target = request.full_path[:-1] if request.full_path.endswith("?") else request.full_path
            return redirect(f"/login?next={quote(target, safe='')}")
        return fn(*args, **kwargs)
    return wrapper

def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if session.get("role") != "admin":
            if request.path.startswith("/api/"):
                status = 403 if session.get("role") else 401
                return json_error("Admin access required.", status)
            target = request.full_path[:-1] if request.full_path.endswith("?") else request.full_path
            return redirect(f"/login?next={quote(target, safe='')}")
        result = fn(*args, **kwargs)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            response = app.make_response(result)
            if response.status_code < 400:
                conn = get_db()
                conn.execute(
                    "INSERT INTO admin_db.admin_audit_log(actor,action,resource) VALUES(?,?,?)",
                    (session.get("staff_username", "admin"), request.method, request.path)
                )
                conn.commit()
                conn.close()
        return result
    return wrapper

def attendance_access_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        role = session.get("role")
        authenticated_student = role == "student" and session.get("student_id")
        if role not in {"teacher", "student"} or (role == "student" and not authenticated_student):
            if request.path.startswith("/api/"):
                status = 403 if role else 401
                return json_error("Student or teacher access required.", status)
            target = request.full_path[:-1] if request.full_path.endswith("?") else request.full_path
            return redirect(f"/login?next={quote(target, safe='')}")
        return fn(*args, **kwargs)
    return wrapper

def json_error(message, status=400):
    return jsonify(success=False, message=message), status

@app.get("/health")
def health_check():
    """Return service and SQLite connectivity status for container health checks."""
    conn = get_db()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return jsonify(status="ok"), 200

@app.route("/login")
def login_page():
    return send_from_directory(BASE_DIR, "login.html")

@app.get("/")
def home_page():
    return send_from_directory(BASE_DIR, "home.html")

@app.get("/teacher")
@app.get("/teachers.html")
@teacher_required
def teacher_page():
    response = send_from_directory(BASE_DIR, "teachers.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get("/admin")
@app.get("/admin.html")
@admin_required
def admin_page():
    return send_from_directory(BASE_DIR, "admin.html")

@app.get("/available-exams")
@app.get("/available_exam.html")
@login_required
def available_exams_page():
    return send_from_directory(BASE_DIR, "available_exam.html")

@app.get("/registrations.html")
@app.get("/assignments.html")
@app.get("/results.html")
@app.get("/events.html")
@app.get("/messages_chat.html")
@app.get("/messages/chat.html")
@app.get("/message/chat.html")
@app.get("/complaints_support.html")
@app.get("/accountsettings.html")
@app.get("/studymaterials.html")
@app.get("/student_pages.css")
@app.get("/student_pages.js")
@login_required
def student_standalone_page():
    page_files = {
        "/student_pages.css": "student_pages.css",
        "/student_pages.js": "student_pages.js",
        "/registrations.html": "registrations.html",
        "/assignments.html": "assignments.html",
        "/results.html": "results.html",
        "/events.html": "events.html",
        "/messages_chat.html": "messages_chat.html",
        "/messages/chat.html": "messages_chat.html",
        "/message/chat.html": "messages_chat.html",
        "/complaints_support.html": "complaints_support.html",
        "/accountsettings.html": "accountsettings.html",
        "/studymaterials.html": "studymaterials.html",
    }
    return send_from_directory(BASE_DIR, page_files[request.path])

@app.route("/dashboard")
@login_required
def dashboard_page():
    return send_from_directory(BASE_DIR, "index.html")

@app.get("/student/<section>")
@login_required
def student_section_page(section):
    if section == "exams":
        return redirect("/available_exam.html")
    if section == "curriculum":
        return redirect("/dashboard")
    section_pages = {
        "registrations": "registrations.html",
        "assignments": "assignments.html",
        "results": "results.html",
        "materials": "studymaterials.html",
        "events": "events.html",
        "messages": "messages_chat.html",
        "complaints": "complaints_support.html",
        "profile": "accountsettings.html",
    }
    if section not in section_pages:
        return "Not found", 404
    return send_from_directory(BASE_DIR, section_pages[section])

@app.route("/attendance")
@app.route("/attendance.html")
@attendance_access_required
def attendance_page():
    return send_from_directory(BASE_DIR, "attendance.html")

@app.route("/timetable")
@login_required
def timetable_page():
    return send_from_directory(BASE_DIR, "timetable.html")

@app.route("/curriculum")
@app.route("/curriculum.html")
@login_required
def curriculum_page():
    return send_from_directory(BASE_DIR, "curriculum.html")

@app.route("/feedback")
@login_required
def feedback_page():
    return send_from_directory(BASE_DIR, "feedback.html")

@app.route("/<path:filename>")
def page_files(filename):
    # Serve only the known HTML pages. The application does not expose database files.
    allowed = {"index.html", "login.html", "timetable.html", "curriculum.html", "feedback.html"}
    if filename in allowed:
        if filename != "login.html" and not session.get("student_id"):
            return redirect("/login")
        return send_from_directory(BASE_DIR, filename)
    return "Not found", 404

@app.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    role = str(data.get("role", "student")).strip().lower()
    username = str(data.get("username", data.get("studentId", ""))).strip()
    password = str(data.get("password", ""))

    if role not in {"student", "teacher", "admin"}:
        return json_error("Choose a valid account type.")

    if role in {"teacher", "admin"}:
        if role == "teacher":
            conn = get_db()
            teacher = conn.execute(
                "SELECT username,password FROM teachers WHERE username=? COLLATE NOCASE",
                (username,),
            ).fetchone()
            conn.close()
            if teacher:
                if not check_password_hash(teacher["password"], password):
                    return json_error("Invalid credentials.", 401)
                username = teacher["username"]
                session.clear()
                session["role"] = "teacher"
                session["staff_username"] = username
                return jsonify(success=True, message="Teacher login successful.", role=role)
        else:
            conn = get_db()
            admin = conn.execute(
                "SELECT username,password FROM admin_db.administrators WHERE username=?", (username,)
            ).fetchone()
            conn.close()
            if admin:
                if not check_password_hash(admin["password"], password):
                    return json_error("Invalid credentials.", 401)
                session.clear()
                session["role"] = "admin"
                session["staff_username"] = username
                return jsonify(success=True, message="Admin login successful.", role=role)

        default_username = "teacher1" if role == "teacher" else ""
        default_password = "teaching" if role == "teacher" else ""
        username_setting = os.environ.get(f"EXAMORA_{role.upper()}_USERNAME", default_username)
        password_setting = os.environ.get(f"EXAMORA_{role.upper()}_PASSWORD", default_password)
        if (not username_setting or not password_setting
                or not hmac.compare_digest(username, username_setting)
                or not hmac.compare_digest(password, password_setting)):
            return json_error("Invalid credentials or staff login is not configured.", 401)
        session.clear()
        session["role"] = role
        session["staff_username"] = username
        return jsonify(success=True, message=f"{role.title()} login successful.", role=role)

    conn = get_db()
    student = conn.execute("SELECT * FROM students WHERE student_id=?", (username,)).fetchone()
    conn.close()
    if not student or not check_password_hash(student["password"], password):
        return json_error("Invalid Student ID or password.", 401)
    session.clear()
    session["role"] = "student"
    session["student_id"] = student["student_id"]
    session["student_name"] = student["name"]
    return jsonify(success=True, message="Login successful.", student={
        "studentId": student["student_id"], "name": student["name"],
        "email": student["email"] or "", "course": student["course"] or ""
    })

@app.get("/api/session")
def session_info():
    role = session.get("role")
    if role not in {"student", "teacher", "admin"}:
        return json_error("Please log in first.", 401)
    return jsonify(role=role)

@app.route("/api/teacher/students", methods=["GET", "POST"])
@teacher_required
def manage_students():
    conn = get_db()
    username = session["staff_username"]
    program = teacher_program_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    if request.method == "GET":
        rows = conn.execute(
            """
            SELECT s.student_id,s.name,s.email,s.course,s.created_at
            FROM students s
            GROUP BY s.student_id
            ORDER BY s.name COLLATE NOCASE
            """
        ).fetchall()
        conn.close()
        return jsonify([
            dict(row) for row in rows
            if student_program_for(row["student_id"], row["course"]) == program
        ])

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    course = str(data.get("course", "")).strip()
    password = str(data.get("password", ""))
    if not all([name, password]):
        conn.close()
        return json_error("Name and password are required.")
    if len(password) < 8:
        conn.close()
        return json_error("Password must contain at least 8 characters.")
    if len(name) > 100 or len(email) > 150 or len(course) > 100:
        conn.close()
        return json_error("One or more fields are too long.")
    course = resolve_student_program(course)
    if not course:
        conn.close()
        return json_error("Choose a faculty from the available options.")
    if course != program:
        conn.close()
        return json_error("You can only add students in your assigned faculty.", 403)
    try:
        conn.execute("BEGIN IMMEDIATE")
        student_id = generate_student_id(conn, course)
        conn.execute(
            "INSERT INTO students(student_id,name,email,course,password) VALUES(?,?,?,?,?)",
            (student_id, name, email or None, course, generate_password_hash(password))
        )
        conn.commit()
        return jsonify(
            success=True,
            message=f"Student added with ID {student_id}.",
            student_id=student_id,
            credentials={
                "student_id": student_id,
                "password": password,
            },
        )
    except sqlite3.IntegrityError:
        return json_error("That email address is already in use.", 409)
    finally:
        conn.close()

@app.route("/api/teacher/students/<student_id>", methods=["PUT", "DELETE"])
@teacher_required
def update_or_delete_student(student_id):
    conn = get_db()
    student = conn.execute(
        "SELECT student_id,course FROM students WHERE student_id=?", (student_id,)
    ).fetchone()
    if not student:
        conn.close()
        return json_error("Student not found.", 404)
    program = teacher_program_for(conn, session["staff_username"])
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    if student_program_for(student_id, student["course"]) != program:
        conn.close()
        return json_error("You can only manage students in your assigned faculty.", 403)

    if request.method == "DELETE":
        delete_student_records(conn, student_id)
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Student deleted.")

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    course = str(data.get("course", "")).strip()
    password = str(data.get("password", ""))
    if not name or len(name) > 100 or len(email) > 150 or len(course) > 100:
        conn.close()
        return json_error("Enter a valid name, email, and faculty.")
    course = resolve_student_program(course)
    if not course:
        conn.close()
        return json_error("Choose a faculty from the available options.")
    if course != program:
        conn.close()
        return json_error("You cannot change a student's faculty.", 403)
    if password and len(password) < 8:
        conn.close()
        return json_error("Password must contain at least 8 characters.")

    try:
        if password:
            conn.execute(
                "UPDATE students SET name=?,email=?,course=?,password=? WHERE student_id=?",
                (name, email or None, course, generate_password_hash(password), student_id)
            )
        else:
            conn.execute(
                "UPDATE students SET name=?,email=?,course=? WHERE student_id=?",
                (name, email or None, course, student_id)
            )
        conn.commit()
        if password:
            return jsonify(
                success=True,
                message="Student updated.",
                credentials={
                    "student_id": student_id,
                    "password": password,
                },
            )
        return jsonify(success=True, message="Student updated.")
    except sqlite3.IntegrityError:
        return json_error("That email address is already in use.", 409)
    finally:
        conn.close()

@app.get("/api/teacher/profile")
@teacher_required
def teacher_profile():
    username = session["staff_username"]
    conn = get_db()
    teacher = conn.execute(
        "SELECT name,email,subject FROM teachers WHERE username=?", (username,)
    ).fetchone()
    profile = conn.execute(
        "SELECT name,email,subject,notifications_enabled FROM teacher_profiles WHERE username=?",
        (username,)
    ).fetchone()
    assigned_subjects = teacher_subjects_for(conn, username)
    faculty = teacher_program_for(conn, username) or ""
    conn.close()
    return jsonify({
        "username": username,
        "name": (profile["name"] if profile and profile["name"] else "") or (teacher["name"] if teacher else username),
        "email": (profile["email"] if profile and profile["email"] else "") or (teacher["email"] if teacher else ""),
        "subject": (profile["subject"] if profile and profile["subject"] else "") or (teacher["subject"] if teacher else ""),
        "faculty": faculty,
        "assigned_subjects": assigned_subjects,
        "notifications_enabled": bool(profile["notifications_enabled"]) if profile else True,
        "password_change_allowed": teacher is not None,
    })

@app.put("/api/teacher/profile")
@teacher_required
def update_teacher_profile():
    username = session["staff_username"]
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    subject = str(data.get("subject", "")).strip()
    notifications_enabled = bool(data.get("notifications_enabled", True))
    password = str(data.get("password", ""))
    if not name or len(name) > 100 or len(email) > 150 or len(subject) > 100:
        return json_error("Enter a valid name, email, and subject.")
    if password and len(password) < 8:
        return json_error("Password must contain at least 8 characters.")

    conn = get_db()
    teacher = conn.execute("SELECT 1 FROM teachers WHERE username=?", (username,)).fetchone()
    if password and not teacher:
        conn.close()
        return json_error("This environment-configured teacher password must be changed in server settings.")
    try:
        if teacher and password:
            conn.execute(
                "UPDATE teachers SET name=?,email=?,subject=?,password=? WHERE username=?",
                (name, email or None, subject, generate_password_hash(password), username)
            )
        elif teacher:
            conn.execute(
                "UPDATE teachers SET name=?,email=?,subject=? WHERE username=?",
                (name, email or None, subject, username)
            )
        conn.execute("""
            INSERT INTO teacher_profiles(username,name,email,subject,notifications_enabled)
            VALUES(?,?,?,?,?)
            ON CONFLICT(username) DO UPDATE SET name=excluded.name,email=excluded.email,
                subject=excluded.subject,notifications_enabled=excluded.notifications_enabled
        """, (username, name, email, subject, int(notifications_enabled)))
        sync_student_teacher_directory(conn, username, name, subject)
        conn.commit()
        return jsonify(success=True, message="Teacher profile updated.")
    except sqlite3.IntegrityError:
        return json_error("That email address is already in use.", 409)
    finally:
        conn.close()

@app.get("/api/teacher/curriculum")
@teacher_required
def teacher_curriculum():
    conn = get_db()
    username = session["staff_username"]
    program = teacher_program_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    rows = conn.execute("""
        SELECT c.program,c.semester,'Semester ' || c.semester AS semester_label,
            c.course_code,c.subject,
            COALESCE(NULLIF(d.name,''),NULLIF(c.professor_name,''),
                NULLIF(c.teacher_username,''),'Unassigned') AS professor
        FROM curriculum c
        LEFT JOIN student_teacher_directory d ON d.username=c.teacher_username
        WHERE c.teacher_username=?
            AND LOWER(TRIM(c.program))=LOWER(?)
        ORDER BY c.program COLLATE NOCASE,c.semester,c.subject COLLATE NOCASE
    """, (username, program)).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.get("/api/teacher/overview")
@teacher_required
def teacher_overview():
    username = session["staff_username"]
    conn = get_db()
    program = teacher_program_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    subjects = teacher_subjects_for(conn, username)
    exam_condition, exam_parameters = teacher_exam_condition("e.name", program, subjects)
    result_condition, result_parameters = teacher_exam_condition("e.name", program, subjects)
    students = conn.execute("SELECT student_id,course FROM students").fetchall()
    faculty_students = {
        row["student_id"] for row in students
        if student_program_for(row["student_id"], row["course"]) == program
    }
    result_rows = conn.execute(f"""
        SELECT r.student_id,s.course
        FROM results r JOIN exams e ON e.code=r.exam_code
        JOIN students s ON s.student_id=r.student_id
        WHERE {result_condition}
    """, result_parameters).fetchall() if subjects else []
    message_rows = conn.execute("""
        SELECT m.student_id,s.course
        FROM teacher_messages m JOIN students s ON s.student_id=m.student_id
        WHERE m.teacher_username=? AND m.reply=''
    """, (username,)).fetchall()
    metrics = {
        "students": len(faculty_students),
        "assignments": conn.execute(
            "SELECT COUNT(*) FROM assignments WHERE teacher_username=?", (username,)
        ).fetchone()[0],
        "materials": conn.execute(
            "SELECT COUNT(*) FROM study_materials WHERE teacher_username=?", (username,)
        ).fetchone()[0],
        "exams": conn.execute(
            f"SELECT COUNT(*) FROM exams e WHERE {exam_condition}", exam_parameters
        ).fetchone()[0] if subjects else 0,
        "marks": sum(1 for row in result_rows
                     if student_program_for(row["student_id"], row["course"]) == program),
        "messages": sum(
            1 for row in message_rows
            if student_program_for(row["student_id"], row["course"]) == program
        ),
        "pending_leave": conn.execute(
            "SELECT COUNT(*) FROM leave_requests WHERE teacher_username=? AND status='Pending'",
            (username,)
        ).fetchone()[0],
    }
    conn.close()
    return jsonify(metrics)

@app.route("/api/teacher/assignments", methods=["GET", "POST"])
@teacher_required
def teacher_assignments():
    username = session["staff_username"]
    conn = get_db()
    if request.method == "GET":
        subjects = teacher_subjects_for(conn, username)
        rows = conn.execute(
            "SELECT * FROM assignments WHERE teacher_username=? ORDER BY due_date,id",
            (username,)
        ).fetchall()
        conn.close()
        allowed = {
            " ".join(subject.split()).casefold()
            for subject in subjects
        }
        return jsonify([
            dict(row) for row in rows
            if " ".join(str(row["subject"]).split()).casefold() in allowed
        ])
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    subject = str(data.get("subject", "")).strip()
    description = str(data.get("description", "")).strip()
    due_date = str(data.get("due_date", "")).strip()
    if not title or not subject or not due_date or len(title) > 150 or len(subject) > 100 or len(description) > 2000:
        conn.close()
        return json_error("Enter an assignment title, subject, due date, and valid description.")
    assigned_subject = teacher_assigned_subject(conn, username, subject)
    if not assigned_subject:
        conn.close()
        return json_error("Choose a subject assigned to your faculty and teacher account.", 403)
    subject = assigned_subject
    try:
        datetime.strptime(due_date, "%Y-%m-%d")
    except ValueError:
        conn.close()
        return json_error("Enter a valid due date.")
    conn.execute("""
        INSERT INTO assignments(teacher_username,title,subject,description,due_date)
        VALUES(?,?,?,?,?)
    """, (username, title, subject, description, due_date))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Assignment created.")

@app.route("/api/teacher/assignments/<int:assignment_id>", methods=["PUT", "DELETE"])
@teacher_required
def teacher_assignment(assignment_id):
    username = session["staff_username"]
    conn = get_db()
    assignment = conn.execute(
        "SELECT id,subject FROM assignments WHERE id=? AND teacher_username=?",
        (assignment_id, username)
    ).fetchone()
    if not assignment:
        conn.close()
        return json_error("Assignment not found.", 404)
    if not teacher_assigned_subject(conn, username, assignment["subject"]):
        conn.close()
        return json_error("Assignment is not in your assigned subject.", 403)
    if request.method == "DELETE":
        conn.execute("DELETE FROM assignments WHERE id=?", (assignment_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Assignment deleted.")
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    subject = str(data.get("subject", "")).strip()
    description = str(data.get("description", "")).strip()
    due_date = str(data.get("due_date", "")).strip()
    if not title or not subject or not due_date or len(title) > 150 or len(subject) > 100 or len(description) > 2000:
        conn.close()
        return json_error("Enter an assignment title, subject, due date, and valid description.")
    assigned_subject = teacher_assigned_subject(conn, username, subject)
    if not assigned_subject:
        conn.close()
        return json_error("Choose a subject assigned to your faculty and teacher account.", 403)
    subject = assigned_subject
    try:
        datetime.strptime(due_date, "%Y-%m-%d")
    except ValueError:
        conn.close()
        return json_error("Enter a valid due date.")
    conn.execute("""
        UPDATE assignments SET title=?,subject=?,description=?,due_date=?
        WHERE id=? AND teacher_username=?
    """, (title, subject, description, due_date, assignment_id, username))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Assignment updated.")

@app.route("/api/teacher/materials", methods=["GET", "POST"])
@teacher_required
def teacher_materials():
    username = session["staff_username"]
    conn = get_db()
    if request.method == "GET":
        subjects = teacher_subjects_for(conn, username)
        rows = conn.execute(
            "SELECT * FROM study_materials WHERE teacher_username=? ORDER BY created_at DESC,id DESC",
            (username,)
        ).fetchall()
        conn.close()
        allowed = {
            " ".join(subject.split()).casefold()
            for subject in subjects
        }
        return jsonify([
            dict(row) for row in rows
            if " ".join(str(row["subject"]).split()).casefold() in allowed
        ])
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    subject = str(data.get("subject", "")).strip()
    description = str(data.get("description", "")).strip()
    link = str(data.get("link", "")).strip()
    if not title or not subject or len(title) > 150 or len(subject) > 100 or len(description) > 2000 or len(link) > 500:
        conn.close()
        return json_error("Enter a title and subject with valid material details.")
    assigned_subject = teacher_assigned_subject(conn, username, subject)
    if not assigned_subject:
        conn.close()
        return json_error("Choose a subject assigned to your faculty and teacher account.", 403)
    subject = assigned_subject
    if link and not link.startswith(("https://", "http://")):
        conn.close()
        return json_error("Material links must start with http:// or https://.")
    conn.execute("""
        INSERT INTO study_materials(teacher_username,title,subject,description,link)
        VALUES(?,?,?,?,?)
    """, (username, title, subject, description, link))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Study material added.")

@app.route("/api/teacher/materials/<int:material_id>", methods=["PUT", "DELETE"])
@teacher_required
def teacher_material(material_id):
    username = session["staff_username"]
    conn = get_db()
    material = conn.execute(
        "SELECT id,subject FROM study_materials WHERE id=? AND teacher_username=?",
        (material_id, username)
    ).fetchone()
    if not material:
        conn.close()
        return json_error("Study material not found.", 404)
    if not teacher_assigned_subject(conn, username, material["subject"]):
        conn.close()
        return json_error("Study material is not in your assigned subject.", 403)
    if request.method == "DELETE":
        conn.execute("DELETE FROM study_materials WHERE id=?", (material_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Study material deleted.")
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    subject = str(data.get("subject", "")).strip()
    description = str(data.get("description", "")).strip()
    link = str(data.get("link", "")).strip()
    if not title or not subject or len(title) > 150 or len(subject) > 100 or len(description) > 2000 or len(link) > 500:
        conn.close()
        return json_error("Enter a title and subject with valid material details.")
    assigned_subject = teacher_assigned_subject(conn, username, subject)
    if not assigned_subject:
        conn.close()
        return json_error("Choose a subject assigned to your faculty and teacher account.", 403)
    subject = assigned_subject
    if link and not link.startswith(("https://", "http://")):
        conn.close()
        return json_error("Material links must start with http:// or https://.")
    conn.execute("""
        UPDATE study_materials SET title=?,subject=?,description=?,link=?
        WHERE id=? AND teacher_username=?
    """, (title, subject, description, link, material_id, username))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Study material updated.")

@app.get("/api/teacher/exams")
@teacher_required
def teacher_exams():
    conn = get_db()
    username = session["staff_username"]
    program = teacher_program_for(conn, username)
    subjects = teacher_subjects_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    if not subjects:
        conn.close()
        return jsonify([])
    exam_condition, parameters = teacher_exam_condition("e.name", program, subjects)
    rows = conn.execute("""
        SELECT e.*,COUNT(r.id) AS registrants
        FROM exams e LEFT JOIN registrations r ON r.exam_code=e.code
        WHERE %s
        GROUP BY e.id ORDER BY e.exam_date,e.exam_time
    """ % exam_condition, parameters).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.route("/api/teacher/results", methods=["GET", "POST"])
@teacher_required
def teacher_results():
    conn = get_db()
    username = session["staff_username"]
    program = teacher_program_for(conn, username)
    subjects = teacher_subjects_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    if not subjects:
        conn.close()
        return json_error("Set your teaching subject in your profile first.", 403)
    if request.method == "GET":
        exam_condition, parameters = teacher_exam_condition("e.name", program, subjects)
        rows = conn.execute("""
            SELECT r.id,r.student_id,s.name AS student_name,s.course,r.exam_code,e.name AS exam_name,
                r.score,r.grade,r.remarks,r.updated_at
            FROM results r JOIN students s ON s.student_id=r.student_id
            JOIN exams e ON e.code=r.exam_code
            WHERE %s
            ORDER BY e.exam_date DESC,s.name COLLATE NOCASE
        """ % exam_condition, parameters).fetchall()
        records = [
            dict(row) for row in rows
            if student_program_for(row["student_id"], row["course"]) == program
        ]
        conn.close()
        for record in records:
            record.pop("course", None)
            record["grade"] = grade_for_score(float(record["score"]))
        return jsonify(records)
    data = request.get_json(silent=True) or {}
    student_id = str(data.get("student_id", "")).strip()
    exam_code = str(data.get("exam_code", "")).strip()
    remarks = str(data.get("remarks", "")).strip()
    try:
        score = float(data.get("score"))
    except (TypeError, ValueError):
        conn.close()
        return json_error("Enter a valid score between 0 and 100.")
    grade = grade_for_score(score)
    if not student_id or not exam_code or len(remarks) > 500 or not 0 <= score <= 100:
        conn.close()
        return json_error("Enter a student, examination, and valid mark.")
    exam = conn.execute(
        "SELECT name,program FROM exams WHERE code=?",
        (exam_code,),
    ).fetchone()
    if not exam:
        conn.close()
        return json_error("Examination not found.", 404)
    if not any(subject_matches(exam["name"], subject) for subject in subjects):
        conn.close()
        return json_error("You can only record marks for your assigned subject.", 403)
    if resolve_student_program(exam["program"]) != program:
        conn.close()
        return json_error("You can only record marks for examinations in your faculty.", 403)
    student = conn.execute(
        "SELECT 1 FROM students WHERE student_id=?", (student_id,)
    ).fetchone()
    if not student:
        conn.close()
        return json_error("Student not found.", 404)
    if not teacher_student_is_allowed(conn, username, student_id):
        conn.close()
        return json_error("You can only record marks for students in your assigned faculty.", 403)
    try:
        existing = conn.execute(
            "SELECT 1 FROM results WHERE student_id=? AND exam_code=?",
            (student_id, exam_code),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO results(student_id,exam_code,score,grade,remarks)
            VALUES(?,?,?,?,?)
            ON CONFLICT(student_id,exam_code) DO UPDATE SET
                score=excluded.score,grade=excluded.grade,remarks=excluded.remarks,
                updated_at=CURRENT_TIMESTAMP
            """,
            (student_id, exam_code, score, grade, remarks)
        )
        conn.commit()
        message = "Student mark updated." if existing else "Student mark recorded."
        return jsonify(success=True, message=message)
    except sqlite3.IntegrityError:
        return json_error("Student or exam was not found, or a mark already exists.", 409)
    finally:
        conn.close()

@app.route("/api/teacher/results/<int:result_id>", methods=["PUT", "DELETE"])
@teacher_required
def teacher_result(result_id):
    conn = get_db()
    username = session["staff_username"]
    program = teacher_program_for(conn, username)
    subjects = teacher_subjects_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    if not subjects:
        conn.close()
        return json_error("Set your teaching subject in your profile first.", 403)
    result = conn.execute("""
        SELECT e.name AS exam_name,e.program,r.student_id,s.course
        FROM results r JOIN exams e ON e.code=r.exam_code
        JOIN students s ON s.student_id=r.student_id
        WHERE r.id=?
    """, (result_id,)).fetchone()
    if not result:
        conn.close()
        return json_error("Result not found.", 404)
    if not any(subject_matches(result["exam_name"], subject) for subject in subjects):
        conn.close()
        return json_error("You can only manage marks for your assigned subject.", 403)
    if resolve_student_program(result["program"]) != program or (
        student_program_for(result["student_id"], result["course"]) != program
    ):
        conn.close()
        return json_error("You can only manage marks for students and examinations in your faculty.", 403)
    if request.method == "DELETE":
        conn.execute("DELETE FROM results WHERE id=?", (result_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Student mark deleted.")
    data = request.get_json(silent=True) or {}
    remarks = str(data.get("remarks", "")).strip()
    try:
        score = float(data.get("score"))
    except (TypeError, ValueError):
        conn.close()
        return json_error("Enter a valid score between 0 and 100.")
    grade = grade_for_score(score)
    if len(remarks) > 500 or not 0 <= score <= 100:
        conn.close()
        return json_error("Enter a valid mark.")
    conn.execute(
        "UPDATE results SET score=?,grade=?,remarks=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (score, grade, remarks, result_id)
    )
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Student mark updated.")

@app.get("/api/teacher/performance")
@teacher_required
def teacher_performance():
    conn = get_db()
    username = session["staff_username"]
    program = teacher_program_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    subjects = teacher_subjects_for(conn, username)
    if not subjects:
        conn.close()
        return jsonify([])

    rows = []
    for subject in subjects:
        subject_pattern = f"{subject.casefold()} %"
        rows.extend(conn.execute("""
            SELECT s.student_id,s.name,s.course,
                ? AS subject,
                (SELECT COUNT(*) FROM attendance a WHERE a.student_id=s.student_id
                    AND (LOWER(TRIM(a.subject))=LOWER(?) OR LOWER(TRIM(a.subject)) LIKE ?))
                    AS attendance_count,
                (SELECT ROUND(100.0*SUM(CASE WHEN a.status='Present' THEN 1 ELSE 0 END)/COUNT(*),1)
                    FROM attendance a WHERE a.student_id=s.student_id
                    AND (LOWER(TRIM(a.subject))=LOWER(?) OR LOWER(TRIM(a.subject)) LIKE ?))
                    AS attendance_rate,
                (SELECT COUNT(*) FROM results r JOIN exams e ON e.code=r.exam_code
                    WHERE r.student_id=s.student_id
                    AND (LOWER(TRIM(e.name))=LOWER(?) OR LOWER(TRIM(e.name)) LIKE ?)
                    AND LOWER(TRIM(e.program))=LOWER(?))
                    AS exams_marked,
                (SELECT ROUND(AVG(r.score),1) FROM results r JOIN exams e ON e.code=r.exam_code
                    WHERE r.student_id=s.student_id
                    AND (LOWER(TRIM(e.name))=LOWER(?) OR LOWER(TRIM(e.name)) LIKE ?)
                    AND LOWER(TRIM(e.program))=LOWER(?))
                    AS average_score
            FROM students s ORDER BY s.name COLLATE NOCASE
        """, (
            subject,
            subject, subject_pattern,
            subject, subject_pattern,
            subject, subject_pattern, program,
            subject, subject_pattern, program,
        )).fetchall())
    records = [
        dict(row) for row in rows
        if student_program_for(row["student_id"], row["course"]) == program
    ]
    conn.close()
    return jsonify(records)

@app.route("/api/teacher/timetable", methods=["GET", "POST"])
@teacher_required
def teacher_timetable():
    username = session["staff_username"]
    conn = get_db()
    teacher = conn.execute("SELECT name FROM teachers WHERE username=?", (username,)).fetchone()
    profile = conn.execute("SELECT name FROM teacher_profiles WHERE username=?", (username,)).fetchone()
    display_name = (profile["name"] if profile and profile["name"] else "") or (teacher["name"] if teacher else username)
    generic_aliases = {
        "teacher1": "Teacher 1",
        "thomas": "Teacher 2",
        "michael": "Teacher 3",
        "emily": "Teacher 4",
        "sarah": "Teacher 5",
    }
    aliases = [display_name, username, generic_aliases.get(username, "")]
    aliases = list(dict.fromkeys(alias for alias in aliases if alias))
    program = teacher_program_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        values, error = teacher_timetable_entry_values(conn, username, display_name, data)
        if error:
            conn.close()
            return json_error(error)
        conn.execute("""
            INSERT INTO timetable(
                program,semester,day,start_time,end_time,subject,teacher,room
            ) VALUES(?,?,?,?,?,?,?,?)
        """, values)
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Teacher timetable entry added.")

    access_condition, access_parameters = teacher_timetable_access_filter(
        username, aliases, program
    )
    rows = conn.execute(f"""
        SELECT t.id,t.program,t.semester,t.day,t.start_time,t.end_time,
            t.subject,t.teacher,t.room
        FROM timetable t
        WHERE {access_condition}
        ORDER BY CASE t.day WHEN 'Monday' THEN 1 WHEN 'Tuesday' THEN 2
            WHEN 'Wednesday' THEN 3 WHEN 'Thursday' THEN 4 WHEN 'Friday' THEN 5
            WHEN 'Saturday' THEN 6 WHEN 'Sunday' THEN 7 ELSE 8 END,t.start_time
    """, access_parameters).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.route("/api/teacher/timetable/<int:entry_id>", methods=["PUT", "DELETE"])
@teacher_required
def teacher_timetable_entry(entry_id):
    username = session["staff_username"]
    conn = get_db()
    teacher = conn.execute("SELECT name FROM teachers WHERE username=?", (username,)).fetchone()
    profile = conn.execute("SELECT name FROM teacher_profiles WHERE username=?", (username,)).fetchone()
    display_name = (profile["name"] if profile and profile["name"] else "") or (teacher["name"] if teacher else username)
    generic_aliases = {
        "teacher1": "Teacher 1",
        "thomas": "Teacher 2",
        "michael": "Teacher 3",
        "emily": "Teacher 4",
        "sarah": "Teacher 5",
    }
    aliases = list(dict.fromkeys(alias for alias in (display_name, username, generic_aliases.get(username, "")) if alias))
    program = teacher_program_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    access_condition, access_parameters = teacher_timetable_access_filter(
        username, aliases, program
    )
    entry = conn.execute(
        f"""SELECT t.id FROM timetable t
            WHERE t.id=? AND {access_condition}""",
        (entry_id, *access_parameters)
    ).fetchone()
    if not entry:
        conn.close()
        return json_error("Schedule entry not found.", 404)

    if request.method == "DELETE":
        conn.execute("DELETE FROM timetable WHERE id=?", (entry_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Schedule entry deleted.")

    data = request.get_json(silent=True) or {}
    values, error = teacher_timetable_entry_values(conn, username, display_name, data)
    if error:
        conn.close()
        return json_error(error)
    conn.execute("""
        UPDATE timetable SET program=?,semester=?,day=?,start_time=?,end_time=?,
            subject=?,teacher=?,room=? WHERE id=?
    """, (*values, entry_id))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Teacher timetable entry updated.")

@app.route("/api/teacher/messages", methods=["GET"])
@teacher_required
def teacher_messages():
    conn = get_db()
    username = session["staff_username"]
    program = teacher_program_for(conn, username)
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 403)
    rows = conn.execute("""
        SELECT m.id,m.student_id,s.name AS student_name,s.course,m.subject,m.message,m.reply,
            m.created_at,m.replied_at
        FROM teacher_messages m JOIN students s ON s.student_id=m.student_id
        WHERE m.teacher_username=? ORDER BY m.created_at DESC,m.id DESC
    """, (username,)).fetchall()
    conn.close()
    records = [
        dict(row) for row in rows
        if student_program_for(row["student_id"], row["course"]) == program
    ]
    for record in records:
        record.pop("course", None)
    return jsonify(records)

@app.put("/api/teacher/messages/<int:message_id>")
@teacher_required
def reply_to_student_message(message_id):
    reply = str((request.get_json(silent=True) or {}).get("reply", "")).strip()
    if not reply or len(reply) > 2000:
        return json_error("Enter a reply of no more than 2000 characters.")
    conn = get_db()
    username = session["staff_username"]
    message = conn.execute("""
        SELECT m.student_id,s.course
        FROM teacher_messages m JOIN students s ON s.student_id=m.student_id
        WHERE m.id=? AND m.teacher_username=?
    """, (message_id, username)).fetchone()
    if not message:
        conn.close()
        return json_error("Student message not found.", 404)
    if not teacher_student_is_allowed(conn, username, message["student_id"]):
        conn.close()
        return json_error("You can only reply to students in your assigned faculty.", 403)
    cur = conn.execute("""
        UPDATE teacher_messages SET reply=?,replied_at=CURRENT_TIMESTAMP
        WHERE id=? AND teacher_username=?
    """, (reply, message_id, username))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return json_error("Student message not found.", 404)
    return jsonify(success=True, message="Reply sent.")

@app.route("/api/teacher/leave-requests", methods=["GET", "POST"])
@teacher_required
def teacher_leave_requests():
    username = session["staff_username"]
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("""
            SELECT id,start_date,end_date,reason,status,created_at FROM leave_requests
            WHERE teacher_username=? ORDER BY created_at DESC,id DESC
        """, (username,)).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])
    data = request.get_json(silent=True) or {}
    start_date = str(data.get("start_date", "")).strip()
    end_date = str(data.get("end_date", "")).strip()
    reason = str(data.get("reason", "")).strip()
    if not reason or len(reason) > 1000:
        conn.close()
        return json_error("Enter a reason of no more than 1000 characters.")
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
        if end < start:
            raise ValueError
    except ValueError:
        conn.close()
        return json_error("Enter valid leave dates; the end date cannot be before the start date.")
    conn.execute("""
        INSERT INTO leave_requests(teacher_username,start_date,end_date,reason)
        VALUES(?,?,?,?)
    """, (username, start_date, end_date, reason))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Leave request submitted for approval.")

@app.get("/api/student/teachers")
@login_required
def student_teacher_directory():
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    program, subjects = scope
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    if program == "Informatics" and not subjects:
        subject_condition, parameters = student_subject_condition("d.subject", scope, conn)
        rows = conn.execute("""
            SELECT d.username,d.name,d.subject FROM student_teacher_directory d
            WHERE NULLIF(TRIM(d.subject),'') IS NOT NULL AND %s
            ORDER BY d.name COLLATE NOCASE
        """ % subject_condition, parameters).fetchall()
    else:
        rows = conn.execute("""
            SELECT DISTINCT d.username,d.name,d.subject
            FROM student_teacher_directory d
            JOIN curriculum c ON c.teacher_username=d.username
            WHERE LOWER(TRIM(c.program))=LOWER(TRIM(?))
            ORDER BY d.name COLLATE NOCASE
        """, (program,)).fetchall()
    rows = [dict(row) for row in rows]
    conn.close()
    return jsonify(rows)

@app.get("/api/student/curriculum")
@login_required
def student_curriculum():
    conn = get_db()
    student = conn.execute(
        "SELECT course FROM students WHERE student_id=?", (session["student_id"],)
    ).fetchone()
    if not student:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    program = student_program_for(session["student_id"], student["course"])
    if not program:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    rows = conn.execute("""
        SELECT c.program,c.semester,'Semester ' || c.semester AS semester_label,
            c.course_code,c.subject,
            COALESCE(NULLIF(d.name,''),NULLIF(c.professor_name,''),
                NULLIF(c.teacher_username,''),'Unassigned') AS professor
        FROM curriculum c
        LEFT JOIN student_teacher_directory d ON d.username=c.teacher_username
        WHERE LOWER(TRIM(c.program))=LOWER(TRIM(?))
        ORDER BY c.semester,c.id
    """, (program,)).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.get("/api/curriculum/programs")
def curriculum_programs_api():
    if session.get("role") not in {"student", "teacher", "admin"}:
        return json_error("Please log in first.", 401)
    return jsonify(available_programs())

@app.get("/api/student/assignments")
@login_required
def student_assignments():
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    subject_condition, parameters = student_subject_condition("a.subject", scope, conn)
    rows = conn.execute("""
        SELECT a.id,a.title,a.subject,a.description,a.due_date,a.created_at,
            a.teacher_username,
            COALESCE(NULLIF(d.name,''),a.teacher_username) AS teacher_name
        FROM assignments a
        JOIN teacher_db.teachers owner ON owner.username=a.teacher_username
        LEFT JOIN student_teacher_directory d ON d.username=a.teacher_username
        LEFT JOIN teacher_profiles owner_profile ON owner_profile.username=owner.username
        WHERE %s
            AND LOWER(TRIM(COALESCE(
                NULLIF(TRIM(owner_profile.faculty),''),owner.faculty,'')))=LOWER(TRIM(?))
            AND EXISTS (
                SELECT 1 FROM curriculum assigned
                WHERE assigned.teacher_username=owner.username
                    AND LOWER(TRIM(assigned.program))=LOWER(TRIM(?))
                    AND LOWER(TRIM(assigned.subject))=LOWER(TRIM(a.subject))
            )
        ORDER BY a.due_date,a.id
    """ % subject_condition, [*parameters, scope[0], scope[0]]).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.get("/api/student/results")
@login_required
def student_results():
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    subject_condition, parameters = student_subject_condition("e.name", scope, conn)
    rows = conn.execute("""
        SELECT r.id,r.exam_code,e.name AS exam_name,e.exam_date,r.score,r.grade,
            r.remarks,r.updated_at
        FROM results r JOIN exams e ON e.code=r.exam_code
        WHERE r.student_id=? AND %s ORDER BY e.exam_date DESC,r.id DESC
    """ % subject_condition, [session["student_id"], *parameters]).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.get("/api/student/materials")
@login_required
def student_materials():
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    subject_condition, parameters = student_subject_condition("m.subject", scope, conn)
    rows = conn.execute("""
        SELECT m.id,m.title,m.subject,m.description,m.link,m.created_at,
            m.teacher_username,
            COALESCE(NULLIF(d.name,''),m.teacher_username) AS teacher_name
        FROM study_materials m
        JOIN teacher_db.teachers owner ON owner.username=m.teacher_username
        LEFT JOIN student_teacher_directory d ON d.username=m.teacher_username
        LEFT JOIN teacher_profiles owner_profile ON owner_profile.username=owner.username
        WHERE %s
            AND LOWER(TRIM(COALESCE(
                NULLIF(TRIM(owner_profile.faculty),''),owner.faculty,'')))=LOWER(TRIM(?))
            AND EXISTS (
                SELECT 1 FROM curriculum assigned
                WHERE assigned.teacher_username=owner.username
                    AND LOWER(TRIM(assigned.program))=LOWER(TRIM(?))
                    AND LOWER(TRIM(assigned.subject))=LOWER(TRIM(m.subject))
            )
        ORDER BY m.created_at DESC,m.id DESC
    """ % subject_condition, [*parameters, scope[0], scope[0]]).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.route("/api/student/messages", methods=["GET", "POST"])
@login_required
def student_messages():
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    if request.method == "GET":
        subject_condition, parameters = student_subject_condition("m.subject", scope, conn)
        rows = conn.execute("""
            SELECT m.id,m.teacher_username,
                COALESCE(NULLIF(d.name,''),m.teacher_username) AS teacher_name,
                m.subject,m.message,m.reply,
                m.created_at,m.replied_at
            FROM teacher_messages m
            LEFT JOIN student_teacher_directory d ON d.username=m.teacher_username
            WHERE m.student_id=? AND %s ORDER BY m.created_at DESC,m.id DESC
        """ % subject_condition, [session["student_id"], *parameters]).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])
    data = request.get_json(silent=True) or {}
    teacher_username = str(data.get("teacher_username", "")).strip()
    subject = str(data.get("subject", "")).strip()
    message = str(data.get("message", "")).strip()
    if not teacher_username or not subject or not message or len(subject) > 150 or len(message) > 2000:
        conn.close()
        return json_error("Choose a teacher and enter a subject and message.")
    if not student_subject_is_allowed(subject, scope, conn):
        conn.close()
        return json_error("Choose a subject from your faculty.", 403)
    teacher_exists = conn.execute(
        "SELECT 1 FROM teachers WHERE username=?", (teacher_username,)
    ).fetchone()
    configured_username = os.environ.get("EXAMORA_TEACHER_USERNAME", "teacher1").strip()
    configured_password = os.environ.get("EXAMORA_TEACHER_PASSWORD", "teaching")
    is_configured_teacher = (
        configured_username and configured_password and teacher_username == configured_username
    )
    if not teacher_exists and not is_configured_teacher:
        conn.close()
        return json_error("Teacher not found.", 404)
    if teacher_exists and teacher_program_for(conn, teacher_username) != scope[0]:
        conn.close()
        return json_error("Choose a teacher assigned to your faculty.", 403)
    if not (scope[0] == "Informatics" and not scope[1]):
        assigned_teacher = conn.execute("""
            SELECT 1 FROM curriculum
            WHERE LOWER(TRIM(program))=LOWER(TRIM(?))
              AND teacher_username=?
              AND (LOWER(TRIM(subject))=LOWER(TRIM(?))
                   OR LOWER(TRIM(?)) LIKE LOWER(TRIM(subject)) || ' %')
        """, (scope[0], teacher_username, subject, subject)).fetchone()
        if not assigned_teacher:
            conn.close()
            return json_error("This teacher is not assigned to that subject in your faculty.", 403)
    conn.execute("""
        INSERT INTO teacher_messages(student_id,teacher_username,subject,message)
        VALUES(?,?,?,?)
    """, (session["student_id"], teacher_username, subject, message))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Message sent to teacher.")

@app.route("/api/student/complaints", methods=["GET", "POST"])
@login_required
def student_complaints():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("""
            SELECT id,category,subject,message,status,admin_reply,created_at,updated_at
            FROM student_complaints WHERE student_id=? ORDER BY created_at DESC,id DESC
        """, (session["student_id"],)).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])

    data = request.get_json(silent=True) or {}
    category = str(data.get("category", "")).strip()
    subject = str(data.get("subject", "")).strip()
    message = str(data.get("message", "")).strip()
    if category not in {"Academic", "Technical", "Facilities", "Other"}:
        conn.close()
        return json_error("Choose a valid support category.")
    if not subject or not message or len(subject) > 150 or len(message) > 2000:
        conn.close()
        return json_error("Enter a subject and message of no more than 2000 characters.")
    conn.execute("""
        INSERT INTO student_complaints(student_id,category,subject,message)
        VALUES(?,?,?,?)
    """, (session["student_id"], category, subject, message))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Your support request has been submitted.")

@app.get("/api/student/subjects")
@login_required
def student_subjects():
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    subject_condition, parameters = student_subject_condition("name", scope, conn)
    subjects_by_name = {
        str(row["name"]).strip().casefold(): str(row["name"]).strip()
        for row in conn.execute(
            "SELECT name FROM exams WHERE NULLIF(TRIM(name),'') IS NOT NULL AND %s"
            % subject_condition,
            parameters,
        ).fetchall()
        if row["name"]
    }

    conn.close()
    return jsonify(sorted(subjects_by_name.values(), key=str.casefold))

@app.get("/api/student/support-info")
@login_required
def student_support_info():
    conn = get_db()
    settings = dict(conn.execute(
        "SELECT setting_key,setting_value FROM app_settings WHERE setting_key IN ('institution_name','support_email')"
    ).fetchall())
    conn.close()
    return jsonify({
        "institution_name": settings.get("institution_name", "EXAMORA"),
        "support_email": settings.get("support_email", "")
    })

@app.put("/api/student/password")
@login_required
def change_student_password():
    data = request.get_json(silent=True) or {}
    current_password = str(data.get("current_password", ""))
    new_password = str(data.get("new_password", ""))
    if len(new_password) < 8:
        return json_error("New password must contain at least 8 characters.")
    conn = get_db()
    student = conn.execute(
        "SELECT password FROM students WHERE student_id=?", (session["student_id"],)
    ).fetchone()
    if not student:
        conn.close()
        session.clear()
        return json_error("Student account not found. Please sign in again.", 401)
    if not check_password_hash(student["password"], current_password):
        conn.close()
        return json_error("Current password is incorrect.", 401)
    conn.execute(
        "UPDATE students SET password=? WHERE student_id=?",
        (generate_password_hash(new_password), session["student_id"])
    )
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Password updated successfully.")

@app.route("/api/admin/leave-requests", methods=["GET"])
@admin_required
def admin_leave_requests():
    conn = get_db()
    rows = conn.execute("""
        SELECT l.id,l.teacher_username,COALESCE(t.name,l.teacher_username) AS teacher_name,
            l.start_date,l.end_date,l.reason,l.status,l.created_at
        FROM leave_requests l LEFT JOIN teachers t ON t.username=l.teacher_username
        ORDER BY CASE l.status WHEN 'Pending' THEN 0 ELSE 1 END,l.created_at DESC
    """).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.put("/api/admin/leave-requests/<int:request_id>")
@admin_required
def admin_update_leave_request(request_id):
    status = str((request.get_json(silent=True) or {}).get("status", "")).strip()
    if status not in {"Pending", "Approved", "Rejected"}:
        return json_error("Choose Pending, Approved, or Rejected.")
    conn = get_db()
    cur = conn.execute("UPDATE leave_requests SET status=? WHERE id=?", (status, request_id))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return json_error("Leave request not found.", 404)
    return jsonify(success=True, message=f"Leave request {status.lower()}.")

@app.get("/api/admin/complaints")
@admin_required
def admin_complaints():
    conn = get_db()
    rows = conn.execute("""
        SELECT c.id,c.student_id,s.name AS student_name,c.category,c.subject,c.message,
            c.status,c.admin_reply,c.created_at,c.updated_at
        FROM student_complaints c JOIN students s ON s.student_id=c.student_id
        ORDER BY CASE c.status WHEN 'Open' THEN 0 WHEN 'In review' THEN 1 ELSE 2 END,
            c.created_at DESC,c.id DESC
    """).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.put("/api/admin/complaints/<int:complaint_id>")
@admin_required
def admin_update_complaint(complaint_id):
    data = request.get_json(silent=True) or {}
    status = str(data.get("status", "")).strip()
    reply = str(data.get("admin_reply", "")).strip()
    if status not in {"Open", "In review", "Resolved"} or len(reply) > 2000:
        return json_error("Choose a valid status and enter a reply under 2000 characters.")
    conn = get_db()
    cur = conn.execute("""
        UPDATE student_complaints SET status=?,admin_reply=?,updated_at=CURRENT_TIMESTAMP
        WHERE id=?
    """, (status, reply, complaint_id))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return json_error("Support request not found.", 404)
    return jsonify(success=True, message="Support request updated.")

@app.route("/api/admin/students", methods=["GET", "POST"])
@admin_required
def admin_students():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute(
            """
            SELECT s.student_id,s.name,s.email,s.course,s.created_at
            FROM students s
            GROUP BY s.student_id
            ORDER BY s.name COLLATE NOCASE
            """
        ).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    course = str(data.get("course", "")).strip()
    password = str(data.get("password", ""))
    if not all([name, password]):
        conn.close()
        return json_error("Name and password are required.")
    if len(password) < 8:
        conn.close()
        return json_error("Password must contain at least 8 characters.")
    if len(name) > 100 or len(email) > 150 or len(course) > 100:
        conn.close()
        return json_error("One or more fields are too long.")
    course = resolve_student_program(course)
    if not course:
        conn.close()
        return json_error("Choose a faculty from the available options.")

    try:
        conn.execute("BEGIN IMMEDIATE")
        student_id = generate_student_id(conn, course)
        conn.execute(
            "INSERT INTO students(student_id,name,email,course,password) VALUES(?,?,?,?,?)",
            (student_id, name, email or None, course, generate_password_hash(password))
        )
        conn.commit()
        return jsonify(
            success=True,
            message=f"Student added with ID {student_id}.",
            student_id=student_id,
        )
    except sqlite3.IntegrityError:
        return json_error("That email address is already in use.", 409)
    finally:
        conn.close()

@app.route("/api/admin/students/<student_id>", methods=["PUT", "DELETE"])
@admin_required
def admin_student(student_id):
    conn = get_db()
    student = conn.execute(
        "SELECT student_id FROM students WHERE student_id=?", (student_id,)
    ).fetchone()
    if not student:
        conn.close()
        return json_error("Student not found.", 404)
    if request.method == "DELETE":
        delete_student_records(conn, student_id)
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Student deleted.")

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    course = str(data.get("course", "")).strip()
    password = str(data.get("password", ""))
    if not name or len(name) > 100 or len(email) > 150 or len(course) > 100:
        conn.close()
        return json_error("Enter a valid name, email, and faculty.")
    course = resolve_student_program(course)
    if not course:
        conn.close()
        return json_error("Choose a faculty from the available options.")
    if not normalize_student_id_for_program(student_id, course):
        conn.close()
        prefix = STUDENT_PROGRAMS[course][0]
        return json_error(f"{course} student IDs must use the {prefix} prefix followed by digits.")
    if password and len(password) < 8:
        conn.close()
        return json_error("Password must contain at least 8 characters.")
    try:
        if password:
            conn.execute(
                "UPDATE students SET name=?,email=?,course=?,password=? WHERE student_id=?",
                (name, email or None, course, generate_password_hash(password), student_id)
            )
        else:
            conn.execute(
                "UPDATE students SET name=?,email=?,course=? WHERE student_id=?",
                (name, email or None, course, student_id)
            )
        conn.commit()
        return jsonify(success=True, message="Student updated.")
    except sqlite3.IntegrityError:
        return json_error("That email address is already in use.", 409)
    finally:
        conn.close()

@app.route("/api/admin/teachers", methods=["GET", "POST"])
@admin_required
def admin_teachers():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute(
            "SELECT username,name,email,subject,faculty,created_at FROM teachers ORDER BY name COLLATE NOCASE"
        ).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    subject = str(data.get("subject", "")).strip()
    faculty = resolve_student_program(data.get("faculty"))
    if not name or not faculty:
        conn.close()
        return json_error("Enter a teacher name and choose a faculty.")
    try:
        username, password = teacher_login_credentials(name, faculty)
    except ValueError as error:
        conn.close()
        return json_error(str(error))
    if len(name) > 100 or len(email) > 150 or len(subject) > 100:
        conn.close()
        return json_error("One or more fields are too long.")
    try:
        conn.execute(
            "INSERT INTO teachers(username,name,email,subject,faculty,password) VALUES(?,?,?,?,?,?)",
            (username, name, email or None, subject, faculty, generate_password_hash(password))
        )
        conn.execute(
            "INSERT INTO teacher_profiles(username,name,email,subject,faculty) VALUES(?,?,?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET name=excluded.name,email=excluded.email,subject=excluded.subject,faculty=excluded.faculty",
            (username, name, email, subject, faculty)
        )
        sync_student_teacher_directory(conn, username, name, subject)
        conn.commit()
        return jsonify(
            success=True,
            message="Teacher added.",
            credentials={"username": username, "password": password},
        )
    except sqlite3.IntegrityError:
        return json_error("That username or email is already in use.", 409)
    finally:
        conn.close()

@app.route("/api/admin/teachers/<username>", methods=["PUT", "DELETE"])
@admin_required
def admin_teacher(username):
    conn = get_db()
    teacher = conn.execute(
        "SELECT username FROM teachers WHERE username=?", (username,)
    ).fetchone()
    if not teacher:
        conn.close()
        return json_error("Teacher not found.", 404)
    if request.method == "DELETE":
        delete_teacher_records(conn, username)
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Teacher deleted.")

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    subject = str(data.get("subject", "")).strip()
    faculty = resolve_student_program(data.get("faculty"))
    password = str(data.get("password", ""))
    if not name or not faculty or len(name) > 100 or len(email) > 150 or len(subject) > 100:
        conn.close()
        return json_error("Enter a valid name, email, faculty, and subject.")
    if password and len(password) < 8:
        conn.close()
        return json_error("Password must contain at least 8 characters.")
    try:
        if password:
            conn.execute(
                "UPDATE teachers SET name=?,email=?,subject=?,faculty=?,password=? WHERE username=?",
                (name, email or None, subject, faculty, generate_password_hash(password), username)
            )
        else:
            conn.execute(
                "UPDATE teachers SET name=?,email=?,subject=?,faculty=? WHERE username=?",
                (name, email or None, subject, faculty, username)
            )
        profile = conn.execute(
            "SELECT notifications_enabled FROM teacher_profiles WHERE username=?",
            (username,)
        ).fetchone()
        conn.execute("""
            INSERT INTO teacher_profiles(username,name,email,subject,faculty,notifications_enabled)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(username) DO UPDATE SET name=excluded.name,email=excluded.email,
                subject=excluded.subject,faculty=excluded.faculty
        """, (username, name, email, subject, faculty, profile["notifications_enabled"] if profile else 1))
        sync_student_teacher_directory(conn, username, name, subject)
        conn.commit()
        return jsonify(success=True, message="Teacher updated.")
    except sqlite3.IntegrityError:
        return json_error("That email address is already in use.", 409)
    finally:
        conn.close()

@app.route("/api/admin/curriculum", methods=["GET", "POST"])
@admin_required
def admin_curriculum():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("""
            SELECT c.id,c.program,c.semester,'Semester ' || c.semester AS semester_label,
                c.course_code,c.subject,c.teacher_username,
                COALESCE(NULLIF(d.name,''),NULLIF(c.professor_name,''),
                    NULLIF(c.teacher_username,''),'Unassigned') AS professor,
                COALESCE(NULLIF(d.name,''),NULLIF(c.professor_name,''),
                    NULLIF(c.teacher_username,''),'') AS professor_name
            FROM curriculum c
            LEFT JOIN student_teacher_directory d ON d.username=c.teacher_username
            ORDER BY c.program COLLATE NOCASE,c.semester,c.subject COLLATE NOCASE
        """).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])

    data = request.get_json(silent=True) or {}
    program = resolve_student_program(data.get("program"))
    subject = str(data.get("subject", "")).strip()
    course_code = str(data.get("course_code", "")).strip().upper()
    if not program:
        conn.close()
        return json_error("Choose one of the four supported faculties.")
    teacher_username, professor_name, assignment_error, error_status = curriculum_assignment(conn, data, program)
    if assignment_error:
        conn.close()
        return json_error(assignment_error, error_status)
    try:
        semester = int(data.get("semester"))
    except (TypeError, ValueError):
        conn.close()
        return json_error("Choose a semester from 1 to 4.")
    if (not program or len(program) > 100 or not subject or len(subject) > 150
            or len(course_code) > 30
            or semester not in range(1, 5)):
        conn.close()
        return json_error("Enter a program, valid semester, subject, and course code of no more than 30 characters.")
    try:
        conn.execute("""
            INSERT INTO curriculum(
                program,semester,subject,course_code,teacher_username,professor_name
            ) VALUES(?,?,?,?,?,?)
        """, (program, semester, subject, course_code, teacher_username, professor_name))
        conn.commit()
        return jsonify(success=True, message="Curriculum subject added.")
    except sqlite3.IntegrityError:
        return json_error("That subject already exists in this program and semester.", 409)
    finally:
        conn.close()

@app.route("/api/admin/curriculum/<int:curriculum_id>", methods=["PUT", "DELETE"])
@admin_required
def admin_curriculum_entry(curriculum_id):
    conn = get_db()
    existing = conn.execute(
        "SELECT program,semester,subject,course_code FROM curriculum WHERE id=?",
        (curriculum_id,)
    ).fetchone()
    if not existing:
        conn.close()
        return json_error("Curriculum subject not found.", 404)
    if request.method == "DELETE":
        conn.execute("""
            DELETE FROM timetable
            WHERE LOWER(TRIM(program))=LOWER(TRIM(?)) AND semester=?
                AND LOWER(TRIM(subject))=LOWER(TRIM(?))
        """, (existing["program"], existing["semester"], existing["subject"]))
        conn.execute("DELETE FROM curriculum WHERE id=?", (curriculum_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Curriculum subject and linked class times deleted.")

    data = request.get_json(silent=True) or {}
    program = resolve_student_program(data.get("program"))
    subject = str(data.get("subject", "")).strip()
    course_code = str(
        data.get("course_code", existing["course_code"])
    ).strip().upper()
    if not program:
        conn.close()
        return json_error("Choose one of the four supported faculties.")
    teacher_username, professor_name, assignment_error, error_status = curriculum_assignment(conn, data, program)
    if assignment_error:
        conn.close()
        return json_error(assignment_error, error_status)
    try:
        semester = int(data.get("semester"))
    except (TypeError, ValueError):
        conn.close()
        return json_error("Choose a semester from 1 to 4.")
    if (not program or len(program) > 100 or not subject or len(subject) > 150
            or len(course_code) > 30
            or semester not in range(1, 5)):
        conn.close()
        return json_error("Enter a program, valid semester, subject, and course code of no more than 30 characters.")
    try:
        conn.execute("""
            UPDATE curriculum SET program=?,semester=?,subject=?,course_code=?,
                teacher_username=?,professor_name=?
            WHERE id=?
        """, (
            program, semester, subject, course_code, teacher_username, professor_name,
            curriculum_id
        ))
        conn.execute("""
            UPDATE timetable SET program=?,semester=?,subject=?,teacher=?
            WHERE LOWER(TRIM(program))=LOWER(TRIM(?)) AND semester=?
                AND LOWER(TRIM(subject))=LOWER(TRIM(?))
        """, (
            program, semester, subject, professor_name,
            existing["program"], existing["semester"], existing["subject"]
        ))
        conn.commit()
        return jsonify(success=True, message="Curriculum subject updated.")
    except sqlite3.IntegrityError:
        return json_error("That subject already exists in this program and semester.", 409)
    finally:
        conn.close()

@app.get("/api/admin/overview")
@admin_required
def admin_overview():
    conn = get_db()
    counts = {
        "students": conn.execute("SELECT COUNT(*) FROM students").fetchone()[0],
        "teachers": conn.execute("SELECT COUNT(*) FROM teachers").fetchone()[0],
        "exams": conn.execute("SELECT COUNT(*) FROM exams").fetchone()[0],
        "registrations": conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0],
        "attendance": conn.execute("SELECT COUNT(*) FROM attendance").fetchone()[0],
        "feedback": conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0],
        "results": conn.execute("SELECT COUNT(*) FROM results").fetchone()[0],
        "events": conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
    }
    present = conn.execute(
        "SELECT COUNT(*) FROM attendance WHERE status='Present'"
    ).fetchone()[0]
    counts["attendance_rate"] = round(present * 100 / counts["attendance"], 1) if counts["attendance"] else 0
    counts["average_rating"] = conn.execute(
        "SELECT ROUND(AVG(rating),1) FROM feedback"
    ).fetchone()[0] or 0
    counts["upcoming_exams"] = conn.execute(
        "SELECT COUNT(*) FROM exams WHERE exam_date >= ?", (date.today().isoformat(),)
    ).fetchone()[0]
    counts["teacher_attendance_today"] = conn.execute(
        "SELECT COUNT(*) FROM admin_db.teacher_attendance WHERE date=?",
        (date.today().isoformat(),)
    ).fetchone()[0]
    counts["teachers_present_today"] = conn.execute(
        "SELECT COUNT(*) FROM admin_db.teacher_attendance WHERE date=? AND status='Present'",
        (date.today().isoformat(),)
    ).fetchone()[0]
    conn.close()
    return jsonify(counts)

@app.route("/api/admin/exams", methods=["GET", "POST"])
@admin_required
def admin_exams():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("""
            SELECT e.*, COUNT(r.id) AS registrants
            FROM exams e LEFT JOIN registrations r ON r.exam_code=e.code
            GROUP BY e.id ORDER BY e.exam_date,e.exam_time
        """).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])

    data = request.get_json(silent=True) or {}
    program = resolve_student_program(data.get("program"))
    if not program:
        conn.close()
        return json_error("Choose a faculty for this examination.")
    values = [
        str(data.get(key, "")).strip()
        for key in ("code", "name", "exam_date", "exam_time", "location",
                    "registration_deadline", "cancellation_deadline", "duration")
    ]
    if not all(values):
        conn.close()
        return json_error("Complete all examination fields.")
    if any(len(value) > 150 for value in values):
        conn.close()
        return json_error("One or more fields are too long.")
    try:
        for value, fmt in ((values[2], "%Y-%m-%d"), (values[5], "%Y-%m-%d"), (values[6], "%Y-%m-%d")):
            datetime.strptime(value, fmt)
        datetime.strptime(values[3], "%H:%M")
    except ValueError:
        conn.close()
        return json_error("Enter valid examination dates and time.")
    try:
        conn.execute("""
            INSERT INTO exams(code,name,program,exam_date,exam_time,location,
                registration_deadline,cancellation_deadline,duration)
            VALUES(?,?,?,?,?,?,?,?,?)
        """, (values[0], values[1], program, *values[2:]))
        conn.commit()
        return jsonify(success=True, message="Examination created.")
    except sqlite3.IntegrityError:
        return json_error("That examination code is already in use.", 409)
    finally:
        conn.close()

@app.route("/api/admin/exams/<code>", methods=["PUT", "DELETE"])
@admin_required
def admin_exam(code):
    conn = get_db()
    if not conn.execute("SELECT 1 FROM exams WHERE code=?", (code,)).fetchone():
        conn.close()
        return json_error("Examination not found.", 404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM exams WHERE code=?", (code,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Examination and related registrations/results deleted.")
    data = request.get_json(silent=True) or {}
    program = resolve_student_program(data.get("program"))
    if not program:
        conn.close()
        return json_error("Choose a faculty for this examination.")
    values = [
        str(data.get(key, "")).strip()
        for key in ("name", "exam_date", "exam_time", "location",
                    "registration_deadline", "cancellation_deadline", "duration")
    ]
    if not all(values) or any(len(value) > 150 for value in values):
        conn.close()
        return json_error("Complete all examination fields with valid lengths.")
    try:
        for value, fmt in ((values[1], "%Y-%m-%d"), (values[4], "%Y-%m-%d"), (values[5], "%Y-%m-%d")):
            datetime.strptime(value, fmt)
        datetime.strptime(values[2], "%H:%M")
    except ValueError:
        conn.close()
        return json_error("Enter valid examination dates and time.")
    try:
        conn.execute("""
            UPDATE exams SET name=?,program=?,exam_date=?,exam_time=?,location=?,
                registration_deadline=?,cancellation_deadline=?,duration=? WHERE code=?
        """, (values[0], program, *values[1:], code))
        conn.commit()
        return jsonify(success=True, message="Examination updated.")
    finally:
        conn.close()

def timetable_entry_values(conn, data):
    program = resolve_student_program(data.get("program"))
    if not program:
        return None, "Choose a faculty."
    try:
        semester = int(data.get("semester"))
    except (TypeError, ValueError):
        return None, "Choose a semester from 1 to 4."
    if semester not in range(1, 5):
        return None, "Choose a semester from 1 to 4."

    values = [
        str(data.get(key, "")).strip()
        for key in ("day", "start_time", "end_time", "subject", "teacher", "room")
    ]
    if not all(values) or any(len(value) > 100 for value in values):
        return None, "Complete all class schedule fields."
    if values[0] not in {
        "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"
    }:
        return None, "Choose a valid day."
    course = conn.execute("""
        SELECT 1 FROM curriculum
        WHERE LOWER(TRIM(program))=LOWER(?)
            AND semester=? AND LOWER(TRIM(subject))=LOWER(?)
    """, (program, semester, values[3])).fetchone()
    if not course:
        return None, "Choose a subject from the selected faculty and semester."
    try:
        if datetime.strptime(values[2], "%H:%M") <= datetime.strptime(values[1], "%H:%M"):
            raise ValueError
    except ValueError:
        return None, "Enter a valid class time range."
    return (program, semester, *values), None

def teacher_timetable_entry_values(conn, username, display_name, data):
    if not isinstance(data, dict):
        return None, "Submit valid class schedule details."
    program = teacher_program_for(conn, username)
    if not program:
        return None, "Your faculty could not be determined. Please contact school staff."
    values, error = timetable_entry_values(conn, {
        **data,
        "program": program,
        "teacher": display_name,
    })
    if error:
        return None, error
    if values[2] not in {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday"}:
        return None, "Choose a weekday from Monday to Friday."
    if not any(subject_matches(values[5], subject) for subject in teacher_subjects_for(conn, username)):
        return None, "Choose a subject assigned to your teacher account."
    return values, None

@app.route("/api/admin/timetable", methods=["GET", "POST"])
@admin_required
def admin_timetable():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("""
            SELECT t.id,t.program,t.semester,t.day,t.start_time,t.end_time,t.subject,
                COALESCE((
                    SELECT NULLIF(TRIM(c.course_code),'')
                    FROM curriculum c
                    WHERE LOWER(TRIM(c.program))=LOWER(TRIM(t.program))
                        AND c.semester=t.semester
                        AND LOWER(TRIM(c.subject))=LOWER(TRIM(t.subject))
                    ORDER BY c.id
                    LIMIT 1
                ),'') AS course_code,
                t.teacher,t.room
            FROM timetable t ORDER BY t.program COLLATE NOCASE,t.semester,CASE t.day
                WHEN 'Monday' THEN 1 WHEN 'Tuesday' THEN 2 WHEN 'Wednesday' THEN 3
                WHEN 'Thursday' THEN 4 WHEN 'Friday' THEN 5 WHEN 'Saturday' THEN 6
                WHEN 'Sunday' THEN 7 ELSE 8 END,t.start_time
        """).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])
    data = request.get_json(silent=True) or {}
    values, error = timetable_entry_values(conn, data)
    if error:
        conn.close()
        return json_error(error)
    conn.execute("""
        INSERT INTO timetable(
            program,semester,day,start_time,end_time,subject,teacher,room
        ) VALUES(?,?,?,?,?,?,?,?)
    """, values)
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Class schedule added.")

@app.route("/api/admin/timetable/<int:entry_id>", methods=["PUT", "DELETE"])
@admin_required
def admin_timetable_entry(entry_id):
    conn = get_db()
    if not conn.execute("SELECT id FROM timetable WHERE id=?", (entry_id,)).fetchone():
        conn.close()
        return json_error("Schedule entry not found.", 404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM timetable WHERE id=?", (entry_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Schedule entry deleted.")
    data = request.get_json(silent=True) or {}
    values, error = timetable_entry_values(conn, data)
    if error:
        conn.close()
        return json_error(error)
    conn.execute("""
        UPDATE timetable SET program=?,semester=?,day=?,start_time=?,end_time=?,
            subject=?,teacher=?,room=? WHERE id=?
    """, (*values, entry_id))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Schedule entry updated.")

@app.route("/api/admin/attendance", methods=["GET"])
@admin_required
def admin_attendance():
    conn = get_db()
    rows = conn.execute("""
        SELECT a.id,a.student_id,s.name AS student_name,a.subject,a.date,a.room,a.status
        FROM attendance a JOIN students s ON s.student_id=a.student_id
        ORDER BY a.date DESC,a.id DESC
    """).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.route("/api/admin/attendance/<int:attendance_id>", methods=["PUT", "DELETE"])
@admin_required
def admin_attendance_entry(attendance_id):
    conn = get_db()
    if not conn.execute("SELECT 1 FROM attendance WHERE id=?", (attendance_id,)).fetchone():
        conn.close()
        return json_error("Attendance record not found.", 404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM attendance WHERE id=?", (attendance_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Attendance record deleted.")
    data = request.get_json(silent=True) or {}
    subject = str(data.get("subject", "")).strip()
    room = str(data.get("room", "")).strip()
    status = str(data.get("status", "")).strip()
    record_date = str(data.get("date", "")).strip()
    if not subject or not room or status not in {"Present", "Absent"}:
        conn.close()
        return json_error("Subject, room, and a valid attendance status are required.")
    try:
        datetime.strptime(record_date, "%Y-%m-%d")
    except ValueError:
        conn.close()
        return json_error("Enter a valid attendance date.")
    try:
        conn.execute("""
            UPDATE attendance SET subject=?,date=?,room=?,status=? WHERE id=?
        """, (subject, record_date, room, status, attendance_id))
        conn.commit()
        return jsonify(success=True, message="Attendance record updated.")
    except sqlite3.IntegrityError:
        return json_error("A matching attendance entry already exists.", 409)
    finally:
        conn.close()

@app.route("/api/admin/teacher-attendance", methods=["GET", "POST"])
@admin_required
def admin_teacher_attendance():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("""
            SELECT a.id,a.teacher_username,
                COALESCE(NULLIF(p.name,''),NULLIF(t.name,''),a.teacher_username) AS teacher_name,
                a.date,a.status,a.check_in_time,a.check_out_time,a.note,
                a.approval_status,a.approved_by,a.approved_at
            FROM admin_db.teacher_attendance a
            LEFT JOIN teachers t ON t.username=a.teacher_username
            LEFT JOIN teacher_profiles p ON p.username=a.teacher_username
            ORDER BY a.date DESC,a.id DESC
        """).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])

    data = request.get_json(silent=True) or {}
    teacher_username = str(data.get("teacher_username", "")).strip()
    record_date = str(data.get("date", "")).strip()
    status = str(data.get("status", "")).strip()
    check_in_time = str(data.get("check_in_time", "")).strip()
    check_out_time = str(data.get("check_out_time", "")).strip()
    note = str(data.get("note", "")).strip()
    if not teacher_username or status not in {"Present", "Absent"}:
        conn.close()
        return json_error("Choose a teacher and a valid attendance status.")
    try:
        datetime.strptime(record_date, "%Y-%m-%d")
    except ValueError:
        conn.close()
        return json_error("Enter a valid attendance date.")
    for time_value in (check_in_time, check_out_time):
        if time_value:
            try:
                datetime.strptime(time_value, "%H:%M")
            except ValueError:
                conn.close()
                return json_error("Enter valid check-in and check-out times.")
    if len(note) > 300:
        conn.close()
        return json_error("Attendance notes must be 300 characters or fewer.")
    if status == "Absent":
        check_in_time = ""
        check_out_time = ""
    if not conn.execute("SELECT 1 FROM teachers WHERE username=?", (teacher_username,)).fetchone():
        conn.close()
        return json_error("Teacher not found.", 404)
    try:
        conn.execute("""
            INSERT INTO admin_db.teacher_attendance(
                teacher_username,date,status,check_in_time,check_out_time,note,
                approval_status,approved_by,approved_at
            ) VALUES(?,?,?,?,?,?,'Approved','admin',CURRENT_TIMESTAMP)
        """, (teacher_username, record_date, status, check_in_time, check_out_time, note))
        conn.commit()
        return jsonify(success=True, message="Teacher attendance saved.")
    except sqlite3.IntegrityError:
        return json_error("Attendance is already recorded for this teacher and date.", 409)
    finally:
        conn.close()

@app.route("/api/admin/teacher-attendance/<int:attendance_id>", methods=["PUT", "DELETE"])
@admin_required
def admin_teacher_attendance_entry(attendance_id):
    conn = get_db()
    if not conn.execute("SELECT 1 FROM admin_db.teacher_attendance WHERE id=?", (attendance_id,)).fetchone():
        conn.close()
        return json_error("Teacher attendance record not found.", 404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM admin_db.teacher_attendance WHERE id=?", (attendance_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Teacher attendance record deleted.")

    data = request.get_json(silent=True) or {}
    teacher_username = str(data.get("teacher_username", "")).strip()
    record_date = str(data.get("date", "")).strip()
    status = str(data.get("status", "")).strip()
    check_in_time = str(data.get("check_in_time", "")).strip()
    check_out_time = str(data.get("check_out_time", "")).strip()
    note = str(data.get("note", "")).strip()
    if not teacher_username or status not in {"Present", "Absent"}:
        conn.close()
        return json_error("Choose a teacher and a valid attendance status.")
    try:
        datetime.strptime(record_date, "%Y-%m-%d")
    except ValueError:
        conn.close()
        return json_error("Enter a valid attendance date.")
    for time_value in (check_in_time, check_out_time):
        if time_value:
            try:
                datetime.strptime(time_value, "%H:%M")
            except ValueError:
                conn.close()
                return json_error("Enter valid check-in and check-out times.")
    if len(note) > 300:
        conn.close()
        return json_error("Attendance notes must be 300 characters or fewer.")
    if status == "Absent":
        check_in_time = ""
        check_out_time = ""
    if not conn.execute("SELECT 1 FROM teachers WHERE username=?", (teacher_username,)).fetchone():
        conn.close()
        return json_error("Teacher not found.", 404)
    try:
        conn.execute("""
            UPDATE admin_db.teacher_attendance
            SET teacher_username=?,date=?,status=?,check_in_time=?,check_out_time=?,note=?
            WHERE id=?
        """, (teacher_username, record_date, status, check_in_time, check_out_time, note, attendance_id))
        conn.commit()
        return jsonify(success=True, message="Teacher attendance record updated.")
    except sqlite3.IntegrityError:
        return json_error("Attendance is already recorded for this teacher and date.", 409)
    finally:
        conn.close()

@app.route("/api/admin/feedback", methods=["GET"])
@admin_required
def admin_feedback():
    conn = get_db()
    rows = conn.execute("""
        SELECT f.id,f.student_id,s.name AS student_name,f.rating,f.comments,f.created_at
        FROM feedback f JOIN students s ON s.student_id=f.student_id
        ORDER BY f.created_at DESC,f.id DESC
    """).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.delete("/api/admin/feedback/<int:feedback_id>")
@admin_required
def delete_feedback(feedback_id):
    conn = get_db()
    cur = conn.execute("DELETE FROM feedback WHERE id=?", (feedback_id,))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return json_error("Feedback entry not found.", 404)
    return jsonify(success=True, message="Feedback deleted.")

@app.route("/api/admin/results", methods=["GET", "POST"])
@admin_required
def admin_results():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("""
            SELECT r.id,r.student_id,s.name AS student_name,r.exam_code,e.name AS exam_name,
                r.score,r.grade,r.remarks,r.updated_at
            FROM results r JOIN students s ON s.student_id=r.student_id
            JOIN exams e ON e.code=r.exam_code ORDER BY e.exam_date DESC,s.name COLLATE NOCASE
        """).fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])
    data = request.get_json(silent=True) or {}
    student_id = str(data.get("student_id", "")).strip()
    exam_code = str(data.get("exam_code", "")).strip()
    grade = str(data.get("grade", "")).strip()
    remarks = str(data.get("remarks", "")).strip()
    try:
        score = float(data.get("score"))
    except (TypeError, ValueError):
        conn.close()
        return json_error("Enter a valid score between 0 and 100.")
    if not student_id or not exam_code or not grade or len(grade) > 20 or len(remarks) > 500 or not 0 <= score <= 100:
        conn.close()
        return json_error("Enter a student, examination, valid score, and grade.")
    if not conn.execute("SELECT 1 FROM students WHERE student_id=?", (student_id,)).fetchone():
        conn.close()
        return json_error("Student not found.", 404)
    try:
        conn.execute("""
            INSERT INTO results(student_id,exam_code,score,grade,remarks)
            VALUES(?,?,?,?,?)
        """, (student_id, exam_code, score, grade, remarks))
        conn.commit()
        return jsonify(success=True, message="Result recorded.")
    except sqlite3.IntegrityError:
        return json_error("Student or exam was not found, or a result already exists.", 409)
    finally:
        conn.close()

@app.route("/api/admin/results/<int:result_id>", methods=["PUT", "DELETE"])
@admin_required
def admin_result(result_id):
    conn = get_db()
    if not conn.execute("SELECT 1 FROM results WHERE id=?", (result_id,)).fetchone():
        conn.close()
        return json_error("Result not found.", 404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM results WHERE id=?", (result_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Result deleted.")
    data = request.get_json(silent=True) or {}
    grade = str(data.get("grade", "")).strip()
    remarks = str(data.get("remarks", "")).strip()
    try:
        score = float(data.get("score"))
    except (TypeError, ValueError):
        conn.close()
        return json_error("Enter a valid score between 0 and 100.")
    if not grade or len(grade) > 20 or len(remarks) > 500 or not 0 <= score <= 100:
        conn.close()
        return json_error("Enter a valid score and grade.")
    conn.execute("""
        UPDATE results SET score=?,grade=?,remarks=?,updated_at=CURRENT_TIMESTAMP WHERE id=?
    """, (score, grade, remarks, result_id))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Result updated.")

@app.route("/api/admin/announcements", methods=["GET", "POST"])
@admin_required
def admin_announcements():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("SELECT * FROM announcements ORDER BY created_at DESC,id DESC").fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    message = str(data.get("message", "")).strip()
    audience = str(data.get("audience", "everyone")).strip()
    if not title or not message or len(title) > 150 or len(message) > 2000 or audience not in {"everyone", "students", "teachers"}:
        conn.close()
        return json_error("Enter a title, message, and valid audience.")
    conn.execute("INSERT INTO announcements(title,message,audience) VALUES(?,?,?)", (title, message, audience))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Announcement published.")

@app.route("/api/admin/announcements/<int:announcement_id>", methods=["PUT", "DELETE"])
@admin_required
def admin_announcement(announcement_id):
    conn = get_db()
    if not conn.execute("SELECT 1 FROM announcements WHERE id=?", (announcement_id,)).fetchone():
        conn.close()
        return json_error("Announcement not found.", 404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM announcements WHERE id=?", (announcement_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Announcement deleted.")
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    message = str(data.get("message", "")).strip()
    audience = str(data.get("audience", "everyone")).strip()
    if not title or not message or len(title) > 150 or len(message) > 2000 or audience not in {"everyone", "students", "teachers"}:
        conn.close()
        return json_error("Enter a title, message, and valid audience.")
    conn.execute("UPDATE announcements SET title=?,message=?,audience=? WHERE id=?",
                 (title, message, audience, announcement_id))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Announcement updated.")

@app.route("/api/admin/events", methods=["GET", "POST"])
@admin_required
def admin_events():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("SELECT * FROM events ORDER BY event_date,id").fetchall()
        conn.close()
        return jsonify([dict(row) for row in rows])
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    description = str(data.get("description", "")).strip()
    event_date = str(data.get("event_date", "")).strip()
    location = str(data.get("location", "")).strip()
    if not title or not event_date or len(title) > 150 or len(description) > 2000 or len(location) > 150:
        conn.close()
        return json_error("Enter a title, date, and valid event details.")
    try:
        datetime.strptime(event_date, "%Y-%m-%d")
    except ValueError:
        conn.close()
        return json_error("Enter a valid event date.")
    conn.execute("INSERT INTO events(title,description,event_date,location) VALUES(?,?,?,?)",
                 (title, description, event_date, location))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Event created.")

@app.route("/api/admin/events/<int:event_id>", methods=["PUT", "DELETE"])
@admin_required
def admin_event(event_id):
    conn = get_db()
    if not conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
        conn.close()
        return json_error("Event not found.", 404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM events WHERE id=?", (event_id,))
        conn.commit()
        conn.close()
        return jsonify(success=True, message="Event deleted.")
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    description = str(data.get("description", "")).strip()
    event_date = str(data.get("event_date", "")).strip()
    location = str(data.get("location", "")).strip()
    if not title or not event_date or len(title) > 150 or len(description) > 2000 or len(location) > 150:
        conn.close()
        return json_error("Enter a title, date, and valid event details.")
    try:
        datetime.strptime(event_date, "%Y-%m-%d")
    except ValueError:
        conn.close()
        return json_error("Enter a valid event date.")
    conn.execute("UPDATE events SET title=?,description=?,event_date=?,location=? WHERE id=?",
                 (title, description, event_date, location, event_id))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Event updated.")

@app.get("/api/admin/settings")
@admin_required
def admin_settings():
    conn = get_db()
    rows = conn.execute("""
        SELECT setting_key,setting_value FROM app_settings
        WHERE setting_key IN ('institution_name','academic_year')
    """).fetchall()
    conn.close()
    return jsonify({row["setting_key"]: row["setting_value"] for row in rows})

@app.put("/api/admin/settings")
@admin_required
def update_admin_settings():
    data = request.get_json(silent=True) or {}
    allowed = {"institution_name": 100, "academic_year": 20}
    if not data or any(key not in allowed or len(str(value).strip()) > allowed.get(key, 0)
                       for key, value in data.items()):
        return json_error("Only institution name and academic year can be updated.")
    conn = get_db()
    for key, value in data.items():
        conn.execute("""
            INSERT INTO app_settings(setting_key,setting_value) VALUES(?,?)
            ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value
        """, (key, str(value).strip()))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Settings saved.")

@app.get("/api/admin/security")
@admin_required
def admin_security():
    conn = get_db()
    rows = conn.execute("""
        SELECT actor,action,resource,created_at FROM admin_db.admin_audit_log
        ORDER BY created_at DESC,id DESC LIMIT 100
    """).fetchall()
    admin_account = conn.execute(
        "SELECT 1 FROM admin_db.administrators WHERE username=?",
        (session.get("staff_username", ""),)
    ).fetchone()
    conn.close()
    return jsonify({
        "admin_username": session.get("staff_username", ""),
        "secret_key_configured": bool(os.environ.get("EXAMORA_SECRET_KEY")),
        "admin_password_configured": bool(admin_account or os.environ.get("EXAMORA_ADMIN_PASSWORD")),
        "recent_activity": [dict(row) for row in rows],
    })

@app.get("/api/announcements")
def public_announcements():
    role = session.get("role")
    if role not in {"student", "teacher", "admin"}:
        return json_error("Please log in first.", 401)
    audience = "students" if role == "student" else "teachers" if role == "teacher" else "everyone"
    conn = get_db()
    scope = None
    if role == "student":
        scope = student_program_subjects(conn, session["student_id"])
        if scope is None:
            conn.close()
            return json_error("Student account not found. Please log in again.", 401)
        if not scope[0]:
            conn.close()
            return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    if role == "teacher":
        preferences = conn.execute(
            "SELECT notifications_enabled FROM teacher_profiles WHERE username=?",
            (session["staff_username"],)
        ).fetchone()
        if preferences and not preferences["notifications_enabled"]:
            conn.close()
            return jsonify([])
    rows = conn.execute("""
        SELECT title,message,audience,created_at FROM announcements
        WHERE audience='everyone' OR audience=? ORDER BY created_at DESC,id DESC
    """, (audience,)).fetchall()
    if role == "student":
        known_subjects = [
            row["subject"] for row in conn.execute(
                "SELECT DISTINCT subject FROM curriculum"
            ).fetchall()
        ]
        rows = [
            row for row in rows
            if not any(subject_matches(row["title"], subject) for subject in known_subjects)
            or student_subject_is_allowed(row["title"], scope, conn)
        ]
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.get("/api/events")
def public_events():
    if session.get("role") not in {"student", "teacher", "admin"}:
        return json_error("Please log in first.", 401)
    conn = get_db()
    rows = conn.execute("""
        SELECT title,description,event_date,location
        FROM events ORDER BY event_date,id
    """).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])

@app.get("/api/me")
@login_required
def me():
    conn = get_db()
    student = conn.execute(
        "SELECT student_id,name,email,course FROM students WHERE student_id=?",
        (session["student_id"],)
    ).fetchone()
    conn.close()
    if not student:
        session.clear()
        return json_error("Student account not found. Please log in again.", 401)
    result = dict(student)
    result["faculty"] = student_program_for(student["student_id"], student["course"]) or ""
    return jsonify(result)

@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(success=True, message="Logged out.")

@app.get("/api/exams")
@login_required
def get_exams():
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    exam_condition, parameters = student_exam_condition(scope, 1, conn)
    rows = conn.execute("""
        SELECT e.*, CASE WHEN r.id IS NULL THEN 0 ELSE 1 END AS registered
        FROM exams e
        LEFT JOIN registrations r
          ON r.exam_code=e.code AND r.student_id=?
        WHERE %s
        ORDER BY e.exam_date,e.exam_time
    """ % exam_condition, [session["student_id"], *parameters]).fetchall()
    exams = [{
        "code": row["code"], "name": row["name"], "date": row["exam_date"],
        "time": row["exam_time"], "location": row["location"],
        "reg": row["registration_deadline"], "cancel": row["cancellation_deadline"],
        "duration": row["duration"], "registered": bool(row["registered"]),
        "program": row["program"]
    } for row in rows]
    curriculum_rows = conn.execute("""
        SELECT c.semester,c.subject,
            COALESCE(NULLIF(d.name,''),NULLIF(c.professor_name,''),
                NULLIF(c.teacher_username,''),'Unassigned') AS professor
        FROM curriculum c
        LEFT JOIN student_teacher_directory d ON d.username=c.teacher_username
        WHERE LOWER(TRIM(c.program))=LOWER(TRIM(?)) AND c.semester=1
        ORDER BY c.semester,c.subject COLLATE NOCASE
    """, (scope[0],)).fetchall()
    for curriculum_row in curriculum_rows:
        if any(subject_matches(row["name"], curriculum_row["subject"]) for row in rows):
            continue
        exams.append({
            "code": "", "name": curriculum_row["subject"], "date": "",
            "time": "", "location": "", "reg": "", "cancel": "",
            "duration": "", "registered": False, "schedulePending": True,
            "semester": curriculum_row["semester"],
            "teacher": curriculum_row["professor"]
        })
    conn.close()
    return jsonify(exams)

@app.post("/api/registrations")
@login_required
def add_registration():
    data = request.get_json(silent=True) or {}
    code = str(data.get("examCode", "")).strip()
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    exam = conn.execute("SELECT * FROM exams WHERE code=?", (code,)).fetchone()
    if not exam:
        conn.close()
        return json_error("Exam not found.", 404)
    if not student_exam_is_allowed(exam, scope, 1, conn):
        conn.close()
        return json_error("This examination is not available for your semester.", 403)
    now = datetime.now()
    deadline = datetime.strptime(exam["registration_deadline"] + " 23:59:59", "%Y-%m-%d %H:%M:%S")
    starts = datetime.strptime(exam["exam_date"] + " " + exam["exam_time"], "%Y-%m-%d %H:%M")
    if now > deadline or now >= starts:
        conn.close()
        return json_error("The registration deadline has passed.", 409)
    try:
        conn.execute("INSERT INTO registrations(student_id,exam_code) VALUES(?,?)",
                     (session["student_id"], code))
        conn.commit()
        return jsonify(success=True, message="Exam registration saved.")
    except sqlite3.IntegrityError:
        return json_error("You are already registered for this exam.", 409)
    finally:
        conn.close()

@app.delete("/api/registrations/<exam_code>")
@login_required
def cancel_registration(exam_code):
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    exam = conn.execute("SELECT * FROM exams WHERE code=?", (exam_code,)).fetchone()
    if not exam:
        conn.close()
        return json_error("Exam not found.", 404)
    if not student_exam_is_allowed(exam, scope, 1, conn):
        conn.close()
        return json_error("This examination is not available for your semester.", 403)
    now = datetime.now()
    deadline = datetime.strptime(exam["cancellation_deadline"] + " 23:59:59", "%Y-%m-%d %H:%M:%S")
    starts = datetime.strptime(exam["exam_date"] + " " + exam["exam_time"], "%Y-%m-%d %H:%M")
    if now > deadline or now >= starts:
        conn.close()
        return json_error("The cancellation deadline or exam start time has passed.", 409)
    cur = conn.execute("DELETE FROM registrations WHERE student_id=? AND exam_code=?",
                       (session["student_id"], exam_code))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return json_error("No registration found to cancel.", 404)
    return jsonify(success=True, message="Registration cancelled.")

@app.route("/api/attendance", methods=["GET", "POST"])
@attendance_access_required
def attendance_api():
    conn = get_db()
    if request.method == "GET":
        query = """
            SELECT a.student_id,a.subject,a.date,a.room,a.status,s.name AS student_name,s.course
            FROM attendance a
            JOIN students s ON s.student_id=a.student_id
        """
        if session["role"] == "student":
            scope = student_program_subjects(conn, session["student_id"])
            if scope is None:
                conn.close()
                return json_error("Student account not found. Please log in again.", 401)
            if not scope[0]:
                conn.close()
                return json_error("Your faculty could not be determined. Please contact school staff.", 409)
            subject_condition, parameters = student_subject_condition("a.subject", scope, conn)
            rows = conn.execute(
                query + " WHERE a.student_id=? AND %s ORDER BY a.date DESC,a.id DESC" % subject_condition,
                [session["student_id"], *parameters]
            ).fetchall()
        else:
            username = session["staff_username"]
            program = teacher_program_for(conn, username)
            if not program:
                conn.close()
                return json_error("Your faculty could not be determined. Please contact school staff.", 403)
            subjects = teacher_subjects_for(conn, username)
            if not subjects:
                conn.close()
                return json_error("Set your teaching subject in your profile first.", 403)
            class_days_by_subject = {}
            for subject in subjects:
                schedule = teacher_schedule_for(conn, username, subject)
                days = {row["day"] for row in schedule}
                if days:
                    class_days_by_subject[subject] = days
            rows = conn.execute(
                query + " ORDER BY a.date DESC,a.id DESC"
            ).fetchall()
            rows = [
                row for row in rows
                if student_program_for(row["student_id"], row["course"]) == program
                and any(subject_matches(row["subject"], subject) for subject in subjects)
                and (
                    not class_days_by_subject
                    or any(
                        subject_matches(row["subject"], subject)
                        and datetime.strptime(row["date"], "%Y-%m-%d").strftime("%A") in days
                        for subject, days in class_days_by_subject.items()
                    )
                )
            ]
        conn.close()
        records = [dict(row) for row in rows]
        for record in records:
            record.pop("course", None)
        return jsonify(records)
    if session["role"] != "teacher":
        conn.close()
        return json_error("Teacher access required to record attendance.", 403)
    data = request.get_json(silent=True) or {}
    student_id = str(data.get("studentId", "")).strip()
    subject = str(data.get("subject", "")).strip()
    room = str(data.get("room", "")).strip()
    status = str(data.get("status", ""))
    record_date = str(data.get("date", date.today().isoformat())).strip()
    if not student_id or not subject or not room or status not in {"Present", "Absent"}:
        conn.close()
        return json_error("Student, subject, room, and status are required.")
    if len(student_id) > 40 or len(subject) > 100 or len(room) > 100:
        conn.close()
        return json_error("One or more fields are too long.")
    subjects = teacher_subjects_for(conn, session["staff_username"])
    assigned_subject = next(
        (assigned for assigned in subjects
         if " ".join(subject.split()).casefold() == " ".join(assigned.split()).casefold()),
        None,
    )
    if not assigned_subject:
        conn.close()
        return json_error("You can only record attendance for your assigned subject.", 403)
    try:
        parsed_date = datetime.strptime(record_date, "%Y-%m-%d")
    except ValueError:
        conn.close()
        return json_error("Enter a valid attendance date.")
    schedule = teacher_schedule_for(
        conn, session["staff_username"], assigned_subject
    )
    class_days = {row["day"] for row in schedule}
    if not class_days:
        conn.close()
        return json_error("No timetable classes are configured for this subject.", 403)
    if parsed_date.strftime("%A") not in class_days:
        conn.close()
        return json_error(
            "Choose a date that matches your scheduled class day(s): "
            + ", ".join(sorted(class_days))
            + "."
        )
    student = conn.execute("SELECT 1 FROM students WHERE student_id=?", (student_id,)).fetchone()
    if not student:
        conn.close()
        return json_error("Student not found.", 404)
    if not teacher_student_is_allowed(conn, session["staff_username"], student_id):
        conn.close()
        return json_error("You can only record attendance for students in your assigned faculty.", 403)
    try:
        conn.execute("""
            INSERT INTO attendance(student_id,subject,date,room,status)
            VALUES(?,?,?,?,?)
        """, (student_id, subject, record_date, room, status))
        conn.commit()
        return jsonify(success=True, message="Attendance saved.", date=record_date)
    except sqlite3.IntegrityError:
        return json_error("Attendance is already recorded for this student, subject, and date.", 409)
    finally:
        conn.close()

@app.post("/api/feedback")
@login_required
def save_feedback():
    data = request.get_json(silent=True) or {}
    try:
        rating = int(data.get("rating", 0))
    except (TypeError, ValueError):
        rating = 0
    comments = str(data.get("comments", "")).strip()
    if rating not in range(1, 6) or not comments:
        return json_error("Please select a rating and enter your suggestions.")
    conn = get_db()
    conn.execute("INSERT INTO feedback(student_id,rating,comments) VALUES(?,?,?)",
                 (session["student_id"], rating, comments))
    conn.commit()
    conn.close()
    return jsonify(success=True, message="Thank you. Your feedback has been saved.")

@app.get("/api/timetable")
@login_required
def get_timetable():
    conn = get_db()
    scope = student_program_subjects(conn, session["student_id"])
    if scope is None:
        conn.close()
        return json_error("Student account not found. Please log in again.", 401)
    if not scope[0]:
        conn.close()
        return json_error("Your faculty could not be determined. Please contact school staff.", 409)
    subject_condition, parameters = student_subject_condition("t.subject", scope, conn)
    rows = conn.execute("""
        SELECT program,semester,day,start_time AS start,end_time AS end,
            subject,teacher,room
        FROM timetable t
        WHERE (COALESCE(NULLIF(TRIM(t.program),''),'')=''
            OR LOWER(TRIM(t.program))=LOWER(?))
            AND %s
        ORDER BY CASE day
            WHEN 'Monday' THEN 1 WHEN 'Tuesday' THEN 2 WHEN 'Wednesday' THEN 3
            WHEN 'Thursday' THEN 4 WHEN 'Friday' THEN 5 WHEN 'Saturday' THEN 6
            WHEN 'Sunday' THEN 7 ELSE 8 END,start_time
    """ % subject_condition, [scope[0], *parameters]).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.put("/api/profile")
@login_required
def update_profile():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    if not name or len(name) > 100 or len(email) > 150:
        return json_error("Enter a valid name and email.")
    conn = get_db()
    try:
        student = conn.execute(
            "SELECT course FROM students WHERE student_id=?", (session["student_id"],)
        ).fetchone()
        if not student:
            return json_error("Student account not found. Please log in again.", 401)
        if "course" in data:
            requested_course = " ".join(str(data.get("course") or "").split()).casefold()
            current_course = " ".join(str(student["course"] or "").split()).casefold()
            if requested_course != current_course:
                return json_error("Faculty/program changes must be made by school staff.", 403)
        conn.execute("UPDATE students SET name=?,email=? WHERE student_id=?",
                     (name, email or None, session["student_id"]))
        conn.commit()
        session["student_name"] = name
        return jsonify(success=True, message="Profile updated.")
    except sqlite3.IntegrityError:
        return json_error("That email address is already used by another student.", 409)
    finally:
        conn.close()

if __name__ == "__main__":
    initialize_database()
    app.run(
        host=os.environ.get("EXAMORA_HOST") or "127.0.0.1",
        port=int(os.environ.get("EXAMORA_PORT") or 5000),
        debug=_env_flag("EXAMORA_DEBUG", True),
    )
