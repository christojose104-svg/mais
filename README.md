# EXAMORA

EXAMORA is a Flask web application for student, teacher, and administrator academic workflows. It serves the HTML/CSS/JavaScript interface from this project, exposes JSON APIs, and stores application data in SQLite.

> **Evaluation setup:** Docker Compose starts without an `.env` file. On a fresh database, the evaluation admin fallback login is `admin` / `admin`. These defaults and the bundled local databases are for coursework and internal evaluation only. Do not expose this setup to the public internet.

## Contents

- [Features](#features)
- [Project layout](#project-layout)
- [Requirements](#requirements)
- [Run with Docker Compose](#run-with-docker-compose)
- [Run locally on Windows](#run-locally-on-windows)
- [Configuration](#configuration)
- [Accounts and roles](#accounts-and-roles)
- [Pages and API](#pages-and-api)
- [Database and migrations](#database-and-migrations)
- [Development and verification](#development-and-verification)
- [Troubleshooting](#troubleshooting)
- [Security and deployment](#security-and-deployment)

## Features

### Students

- Sign in with a student ID and password.
- View exams, register or cancel before the configured deadlines, and review results.
- View faculty curriculum, timetable, attendance, assignments, study materials, campus events, and announcements.
- Update profile details and password, submit feedback and support complaints, and message teachers.
- See academic content scoped to the student's assigned faculty/program.

### Teachers

- View an overview of students and academic activity.
- Manage students in the teacher's assigned faculty.
- Create and manage assignments, study materials, marks/results, and timetable entries.
- Record class attendance, reply to student messages, update teacher profile information, and submit leave requests.
- See examinations, curriculum, announcements, and student records within their assigned program and subjects.

### Administrators

- Manage student and teacher accounts and curriculum.
- Manage exams, registrations, academic timetable, class and staff attendance, results, events, and announcements.
- Review feedback, student complaints, and teacher leave requests.
- Configure the displayed institution name and academic year and view the administrator activity log.

Four student programs are supported: Informatics, Mechanics, Public Administration, and Civil Engineering. Staff assign a student's program. Students cannot change it themselves. Student IDs created by staff use program-specific prefixes: `STU`, `STUM`, `STUP`, or `STUC`.

## Project layout

| Path | Purpose |
|---|---|
| `app.py` | Flask application, page routes, JSON APIs, authorization, SQLite access, schema setup, and migrations. |
| `database.py` | Command-line entry point to initialize/migrate the SQLite databases without starting the web server. |
| `*.html` | Login, student, teacher, and administrator pages. |
| `student_pages.css`, `student_pages.js` | Shared student portal styling and browser-side behavior. |
| `static/` | Shared static assets, including dark-mode resources and images. |
| `requirements.txt` | Python runtime dependencies. |
| `Dockerfile` | Production-oriented image using Python 3.13, a non-root user, Gunicorn, and a health check. |
| `docker-entrypoint.sh` | Initializes the database before starting the container command. |
| `compose.yaml` | Docker Compose service and persistent SQLite volume. |
| `.env.example` | Optional Compose configuration overrides. |
| `database/` | Local SQLite databases and migration backups; excluded from the Docker build context. |

## Requirements

### Docker

- Docker Engine with Docker Compose v2 (`docker compose`).

### Local development

- Windows, macOS, or Linux.
- Python 3.10 or later.
- `pip`.

The container uses Python 3.13. On Windows, `gunicorn` is not installed because the local development server is used instead.

## Run with Docker Compose

From the project directory:

```sh
docker compose up --build -d
```

Open [http://localhost:5000](http://localhost:5000). To see startup progress and application logs:

```sh
docker compose ps
docker compose logs -f examora
```

The container runs Gunicorn on port 5000 and has a `/health` check. SQLite files are persisted in the Docker named volume `examora_data`; rebuilding the image or running `docker compose down` does not remove that data.

Stop the service with:

```sh
docker compose down
```

**Avoid `docker compose down -v` unless you intend to delete the persisted database volume.**

To select another host port, set `EXAMORA_PORT` in a `.env` file or in your shell. For example, on PowerShell:

```powershell
$env:EXAMORA_PORT = "8080"
docker compose up --build -d
```

The app remains on port 5000 inside the container; this maps it to `http://localhost:8080` on the host.

### Existing project database files

The Compose named volume starts independently from the checked-out `database/` directory. It will initialize new databases if empty; it does not automatically copy local database files into the volume. To use the local database directory instead, change the volume entry in `compose.yaml` from:

```yaml
- examora_data:/app/database
```

to:

```yaml
- ./database:/app/database
```

The container runs as UID `10001`. Ensure a bind-mounted directory is writable by that user, especially on Linux. Back up the data before switching database locations.

## Run locally on Windows

In PowerShell, from the project directory:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

If `py` is unavailable, use `python` to create the virtual environment. Open [http://127.0.0.1:5000](http://127.0.0.1:5000). Stop the development server with `Ctrl+C`.

The local `app.py` entry point initializes databases and runs Flask with debug enabled by default. It binds to `127.0.0.1` by default. Do not use the Flask development server for production.

To initialize or migrate databases without running the web server:

```powershell
python database.py
```

## Configuration

Compose accepts optional overrides from a `.env` file in the project directory. To create one:

```powershell
Copy-Item .env.example .env
```

Compose works without this file using the defaults below.

| Variable | Compose default | Description |
|---|---|---|
| `EXAMORA_PORT` | `5000` | Host port mapped to container port 5000. |
| `EXAMORA_SECRET_KEY` | `examora-internal-evaluation-only` | Flask session-signing key. Evaluation default only. |
| `EXAMORA_ADMIN_USERNAME` | `admin` | Optional fallback admin login when the database has no matching admin account. |
| `EXAMORA_ADMIN_PASSWORD` | `admin` | Password for the fallback admin login. |
| `EXAMORA_TEACHER_USERNAME` | Empty | Optional fallback teacher username. Empty disables this Compose fallback. |
| `EXAMORA_TEACHER_PASSWORD` | Empty | Optional fallback teacher password. Empty disables this Compose fallback. |
| `EXAMORA_SESSION_COOKIE_SECURE` | `false` | Set to `true` when the app is reached over HTTPS through a TLS-terminating reverse proxy. |

The app also reads these settings when run outside Compose:

| Variable | Application default | Description |
|---|---|---|
| `EXAMORA_HOST` | `127.0.0.1` | Address used by the local Flask development server. The Docker image sets this to `0.0.0.0`. |
| `EXAMORA_PORT` | `5000` | Port used by the local Flask development server. The Docker image sets this to `5000`. |
| `EXAMORA_DEBUG` | `true` locally; `0` in the image | Enables the Flask development debugger when running `python app.py`. Keep it disabled in production. |
| `EXAMORA_DATABASE_DIR` | `database/` next to `app.py` | Directory containing `students.db`, `admin.db`, `teachers.db`, and any legacy `examora.db`. |

The admin environment credentials are a **fallback login**, not an account-creation operation. If an account with the submitted username already exists in `admin.db`, the password stored in that database is checked and the fallback is not used.

## Accounts and roles

The login screen asks the user to select Student, Teacher, or Admin:

- **Students** must exist in `students.db`; public registration is disabled. Staff create accounts from their workspace. Passwords are stored as hashes.
- **Teachers** sign in using an account created by an administrator. The optional teacher environment login is a fallback when a matching teacher account does not exist. Compose leaves it disabled by default.
- **Administrators** normally sign in using an account in `admin.db`. The Compose `admin` / `admin` fallback is available when a matching admin account is not present.

An existing database may already contain users and admin accounts; those stored credentials take precedence over fallback credentials for the same username. Do not assume the evaluation fallback can replace or reset a password already stored in the database.

Sessions use Flask's signed session cookie. The cookie is HTTP-only, SameSite=Lax, and not marked Secure by default to permit local HTTP evaluation. Use HTTPS and set `EXAMORA_SESSION_COOKIE_SECURE=true` when deploying behind a TLS-terminating proxy.

## Pages and API

### Main pages

| URL | Access | Page |
|---|---|---|
| `/` | Public | Home page. |
| `/login` | Public | Login page. |
| `/dashboard` | Student | Student dashboard. |
| `/available-exams` | Student | Exam catalogue and registration. |
| `/registrations.html` | Student | Student exam registrations. |
| `/assignments.html` | Student | Student assignments. |
| `/results.html` | Student | Results. |
| `/studymaterials.html` | Student | Study materials. |
| `/attendance` | Student or teacher | Class attendance. |
| `/timetable` | Student | Student timetable. |
| `/curriculum` | Student | Student curriculum. |
| `/events.html` | Student | Events and announcements. |
| `/messages_chat.html` | Student | Student-teacher messages. |
| `/complaints_support.html` | Student | Complaints and support requests. |
| `/accountsettings.html` | Student | Profile and account settings. |
| `/feedback` | Student | Feedback form. |
| `/teacher` | Teacher | Teacher workspace. |
| `/admin` | Admin | Administrator workspace. |

Unauthenticated page requests redirect to the login page; protected API requests return JSON errors with HTTP 401 or 403.

### JSON API inventory

The browser client calls the `/api/...` endpoints. Login accepts a JSON body containing `role`, `username` (or `studentId` for a student), and `password`. Successful login creates a role-specific Flask session; `/api/logout` clears it. APIs generally accept and return JSON. Mutation endpoints use `POST`, `PUT`, or `DELETE` as listed below.

| Endpoint | Methods | Access / purpose |
|---|---|---|
| `/api/login` | `POST` | Authenticate a student, teacher, or admin. |
| `/api/logout` | `POST` | End the current session. |
| `/api/session`, `/api/me` | `GET` | Current session or user profile. |
| `/api/exams` | `GET` | Student exam catalogue. |
| `/api/registrations`, `/api/registrations/<exam_code>` | `POST`, `DELETE` | Register for or cancel an exam. |
| `/api/attendance` | `GET`, `POST` | Student attendance view and teacher attendance entry. |
| `/api/feedback` | `POST` | Submit student feedback. |
| `/api/timetable` | `GET` | Student timetable. |
| `/api/profile` | `PUT` | Update the signed-in student's profile. |
| `/api/announcements`, `/api/events` | `GET` | Published announcements and events for the signed-in role. |
| `/api/student/teachers`, `/api/student/curriculum`, `/api/student/subjects` | `GET` | Student teacher directory, curriculum, and subjects. |
| `/api/student/assignments`, `/api/student/results`, `/api/student/materials` | `GET` | Student academic records. |
| `/api/student/messages` | `GET`, `POST` | Student message history and sending messages. |
| `/api/student/complaints` | `GET`, `POST` | Student support requests. |
| `/api/student/password` | `PUT` | Change student password. |
| `/api/student/support-info` | `GET` | Support contact information. |
| `/api/teacher/students`, `/api/teacher/students/<student_id>` | `GET`, `POST`, `PUT`, `DELETE` | Teacher student management within assigned program. |
| `/api/teacher/profile`, `/api/teacher/curriculum`, `/api/teacher/overview` | `GET`; profile also `PUT` | Teacher profile, curriculum, and overview. |
| `/api/teacher/assignments`, `/api/teacher/assignments/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Teacher assignments. |
| `/api/teacher/materials`, `/api/teacher/materials/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Teacher study materials. |
| `/api/teacher/exams` | `GET` | Teacher exam information. |
| `/api/teacher/results`, `/api/teacher/results/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Teacher marks and results. |
| `/api/teacher/performance` | `GET` | Teacher performance information. |
| `/api/teacher/timetable`, `/api/teacher/timetable/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Teacher timetable entries. |
| `/api/teacher/messages`, `/api/teacher/messages/<id>` | `GET`, `PUT` | Teacher message inbox and replies. |
| `/api/teacher/leave-requests` | `GET`, `POST` | Teacher leave requests. |
| `/api/admin/overview` | `GET` | Admin dashboard overview. |
| `/api/admin/students`, `/api/admin/students/<student_id>` | `GET`, `POST`, `PUT`, `DELETE` | Admin student management. |
| `/api/admin/teachers`, `/api/admin/teachers/<username>` | `GET`, `POST`, `PUT`, `DELETE` | Admin teacher management. |
| `/api/admin/curriculum`, `/api/admin/curriculum/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Curriculum management. |
| `/api/admin/exams`, `/api/admin/exams/<code>` | `GET`, `POST`, `PUT`, `DELETE` | Exam schedule management. |
| `/api/admin/timetable`, `/api/admin/timetable/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Admin timetable management. |
| `/api/admin/attendance`, `/api/admin/attendance/<id>` | `GET`, `PUT`, `DELETE` | Class attendance review and management. |
| `/api/admin/teacher-attendance`, `/api/admin/teacher-attendance/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Staff attendance and approval. |
| `/api/admin/results`, `/api/admin/results/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Admin results management. |
| `/api/admin/feedback`, `/api/admin/feedback/<id>` | `GET`; feedback deletion uses `DELETE` | Feedback review. |
| `/api/admin/announcements`, `/api/admin/announcements/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Announcement management. |
| `/api/admin/events`, `/api/admin/events/<id>` | `GET`, `POST`, `PUT`, `DELETE` | Event management. |
| `/api/admin/complaints`, `/api/admin/complaints/<id>` | `GET`, `PUT` | Review and respond to support requests. |
| `/api/admin/leave-requests`, `/api/admin/leave-requests/<id>` | `GET`, `PUT` | Review teacher leave requests. |
| `/api/admin/settings` | `GET`, `PUT` | Institution name and academic year. |
| `/api/admin/security` | `GET` | Admin activity and configuration status. |
| `/health` | `GET` | Service and SQLite connectivity check; returns `{"status":"ok"}` when healthy. |

`<id>`, `<student_id>`, `<username>`, and `<code>` represent resource identifiers. Exact validation and response fields are enforced by the corresponding route in `app.py`.

## Database and migrations

The app connects three SQLite databases under `EXAMORA_DATABASE_DIR`:

| Database | Main data |
|---|---|
| `students.db` | Student accounts and canonical student portal data: exams, registrations, class attendance, feedback, timetable, results, curriculum, assignments, study materials, messages, complaints, events, and announcements. |
| `teachers.db` | Teacher login accounts and teacher leave requests. |
| `admin.db` | Administrator accounts and audit log, plus teacher staff attendance and its approval state. |

Teacher and administrator operations that manage shared academic records read/write those records in `students.db`. Teacher staff attendance is separate from student class attendance.

Database tables, indexes, seed curriculum, and schema upgrades are handled by `initialize_database()` in `app.py`. It runs automatically when starting with `python app.py` or through the Docker entrypoint. `python database.py` runs the same initialization/migration work manually.

For older installations, startup can copy shared records from split role databases into `students.db`. When a legacy `database/examora.db` is present and the relevant migration has not run, the app creates a timestamped backup before importing its records. Migration markers in `students.db` prevent the same import from being repeated. Source databases are retained as a safety copy.

The Docker build does not bundle local `.db` files. Compose uses its own persistent volume, so it starts with a new database unless you import records or use the bind-mount option above. Protect and back up the data volume: deleting it permanently removes the application's persistent data. Never edit a live SQLite database with a text editor.

## Development and verification

Install dependencies into an active virtual environment:

```sh
python -m pip install -r requirements.txt
```

Useful checks from the project directory:

```sh
python -m compileall app.py database.py
python database.py
docker compose config
```

The project does not define a separate test runner in `requirements.txt`. Check the health endpoint after starting the service:

```sh
curl http://localhost:5000/health
```

Expected response: `{"status":"ok"}`. If you change a Dockerfile dependency, rebuild the image with `docker compose up --build -d`.

## Troubleshooting

### The port is already in use

Set a different host port, for example `EXAMORA_PORT=8080`, then open `http://localhost:8080`. The container port remains 5000.

### `docker compose` cannot connect to Docker

Start Docker Desktop (Windows/macOS) or the Docker Engine service (Linux), then retry. `docker compose config` can validate YAML without starting containers, but building or running requires a working engine.

### The login does not accept `admin` / `admin`

The fallback only applies when there is no administrator record with username `admin` in `admin.db`. A matching stored account always uses its stored password. For a fresh Compose volume, verify the container started successfully and check logs with `docker compose logs examora`.

### Student or teacher login is unavailable

Student and teacher accounts are database-backed. They must already exist or be created from an authorized staff workspace. The Compose teacher fallback is disabled unless both teacher environment variables are set.

### Data disappeared after changing the setup

Compose's named volume and the local `database/` directory are separate data stores. Switching from one to the other does not copy data. Check which volume is mounted before removing containers or volumes, and do not run `docker compose down -v` if the data is needed.

### Health check fails

Check `docker compose logs examora` for database initialization errors. The health endpoint opens the configured SQLite databases, so filesystem ownership or an invalid bind mount can prevent the check from succeeding.

## Security and deployment

The no-configuration defaults are purposely weak for internal evaluation. The application contains student data and must not be exposed publicly with these defaults.

Before any real or internet-facing deployment:

1. Replace `EXAMORA_SECRET_KEY` with a unique, high-entropy value.
2. Replace the fallback admin credentials and disable unused fallback teacher credentials.
3. Use HTTPS and set `EXAMORA_SESSION_COOKIE_SECURE=true` when HTTPS terminates at a reverse proxy.
4. Keep debug mode disabled; the Docker image already sets `EXAMORA_DEBUG=0` and runs Gunicorn as a non-root user.
5. Restrict network access, protect the SQLite volume, and establish tested backups.
6. Review and remove evaluation accounts and sample data as appropriate.

The app does not configure TLS itself. Put a properly configured reverse proxy or managed HTTPS endpoint in front of it for production use.
