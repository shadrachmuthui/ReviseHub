import sqlite3
import os
import uuid
import time
from flask import (
    Flask, render_template, request, session, redirect, jsonify, flash)

from werkzeug.security import (
    generate_password_hash, check_password_hash)

from google import genai
from google.genai import types

# If the AI says the model isn't found, change only this name
# Tried in order. If the first is busy or unavailable, the next is used
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash"]

# The client reads your key from the GEMINI_API_KEY variable
try:
    ai_client = genai.Client()
except Exception as e:
    print("Gemini is not set up:", e)
    ai_client = None

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me")

# DATABASE PATH
DATABASE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "database.db")

# FOLDER FOR PROFILE PHOTOS
UPLOAD_FOLDER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 8 MB limit


# DATABASE CONNECTION
def get_db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# INITIALIZE DATABASE
def init_db():
    conn = get_db()

    # USERS TABLE
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT DEFAULT 'student'
        )
    """)

    columns = [
        row[1] for row in conn.execute(
            "PRAGMA table_info(users)"
        ).fetchall()
    ]

    if "email" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT")

    # Profile columns
    for column in ("full_name", "course", "bio", "photo"):
        if column not in columns:
            conn.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")

    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS
        unique_user_email ON users(email)
    """)

    # LEARNING JOURNEYS TABLE
    conn.execute("""
        CREATE TABLE IF NOT EXISTS learning_journeys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            prompt TEXT NOT NULL,
            status TEXT DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """)

    # LESSONS TABLE
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lessons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            journey_id INTEGER NOT NULL,
            topic TEXT NOT NULL,
            content TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (journey_id)
            REFERENCES learning_journeys(id)
            ON DELETE CASCADE
        )
    """)

    # Add a "done" column to lessons if it doesn't exist yet
    lesson_columns = [
        row[1] for row in conn.execute(
            "PRAGMA table_info(lessons)"
        ).fetchall()
    ]

    if "done" not in lesson_columns:
        conn.execute("""
            ALTER TABLE lessons ADD COLUMN done INTEGER DEFAULT 0
        """)

    # CHAT MESSAGES INSIDE A LESSON
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lesson_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lesson_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (lesson_id)
            REFERENCES lessons(id)
            ON DELETE CASCADE
        )
    """)

    conn.commit()
    conn.close()


init_db()

# HOME PAGE
@app.route("/")
def home():
    return render_template("index.html")


# STUDENT REGISTRATION
@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    username = ""
    email = ""

    if request.method == "POST":
        username = request.form["username"].strip()
        email = request.form["email"].strip()
        password = request.form["password"]

        if len(username) < 3:
            error = "Username must be at least 3 characters."
        elif "@" not in email or "." not in email:
            error = "Please enter a valid email address."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        else:
            conn = get_db()

            try:
                name_taken = conn.execute(
                    "SELECT 1 FROM users WHERE username = ?",
                    (username,)).fetchone()
                email_taken = conn.execute(
                    "SELECT 1 FROM users WHERE email = ?",
                    (email,)).fetchone()

                if name_taken:
                    error = "That username is already taken."
                elif email_taken:
                    error = "That email is already registered."
                else:
                    conn.execute("""
                        INSERT INTO users
                        (username, email, password, role)
                        VALUES (?, ?, ?, ?)
                    """, (username, email,
                          generate_password_hash(password), "student"))
                    conn.commit()

                    flash("Account created. Please log in.")
                    return redirect("/login")

            except sqlite3.IntegrityError:
                error = "Username or email already exists."

            finally:
                conn.close()

    return render_template(
        "register.html", error=error, username=username, email=email)

# STUDENT LOGIN
@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    email = ""

    if request.method == "POST":
        email = request.form["email"].strip()
        password = request.form["password"]

        conn = get_db()

        user = conn.execute("""
            SELECT id, username, password, role
            FROM users
            WHERE email = ?
        """, (email,)).fetchone()

        conn.close()

        if user and check_password_hash(user[2], password):
            session.clear()
            session["user_id"] = user[0]
            session["username"] = user[1]
            session["role"] = user[3]

            return redirect("/dashboard")

        # Same message for a wrong email or a wrong password
        error = "Incorrect email or password."

    return render_template("login.html", error=error, email=email)

# PROGRESS HELPER
def journey_progress(conn, journey_id):
    total = conn.execute("""
        SELECT COUNT(*) FROM lessons WHERE journey_id = ?
    """, (journey_id,)).fetchone()[0]

    done = conn.execute("""
        SELECT COUNT(*) FROM lessons
        WHERE journey_id = ? AND done = 1
    """, (journey_id,)).fetchone()[0]

    percent = round(done / total * 100) if total else 0
    return percent


# STUDENT DASHBOARD
@app.route("/dashboard")
def dashboard():
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()

    # Name and photo for the greeting
    user = conn.execute("""
        SELECT username, full_name, photo
        FROM users
        WHERE id = ?
    """, (session["user_id"],)).fetchone()

    if user is None:
        conn.close()
        session.clear()
        return redirect("/login")

    display_name = user[1] or user[0]
    photo = user[2]

    journey = None

    # The journey the student last opened
    journey_id = session.get("active_journey_id")
    if journey_id:
        journey = conn.execute("""
            SELECT id, title, prompt, status
            FROM learning_journeys
            WHERE id = ? AND user_id = ?
        """, (journey_id, session["user_id"])).fetchone()

    # Otherwise, the newest journey
    if journey is None:
        journey = conn.execute("""
            SELECT id, title, prompt, status
            FROM learning_journeys
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """, (session["user_id"],)).fetchone()

    progress = journey_progress(conn, journey[0]) if journey else 0

    # Stats for the overview
    journey_count = conn.execute("""
        SELECT COUNT(*) FROM learning_journeys
        WHERE user_id = ?
    """, (session["user_id"],)).fetchone()[0]

    totals = conn.execute("""
        SELECT COUNT(lessons.id), SUM(lessons.done)
        FROM lessons
        JOIN learning_journeys
          ON learning_journeys.id = lessons.journey_id
        WHERE learning_journeys.user_id = ?
    """, (session["user_id"],)).fetchone()

    lessons_total = totals[0] or 0
    lessons_done = totals[1] or 0
    overall_progress = (
        round(lessons_done / lessons_total * 100) if lessons_total else 0)

    # Up to three other journeys, newest first
    other_rows = conn.execute("""
        SELECT id, title, prompt, status
        FROM learning_journeys
        WHERE user_id = ? AND id != ?
        ORDER BY created_at DESC, id DESC
        LIMIT 3
    """, (session["user_id"], journey[0] if journey else 0)).fetchall()

    others = []
    for row in other_rows:
        others.append({
            "id": row[0],
            "title": row[1],
            "prompt": row[2],
            "status": row[3],
            "progress": journey_progress(conn, row[0]),
        })

    conn.close()

    return render_template(
        "dashboard.html",
        display_name=display_name,
        photo=photo,
        active_journey=journey,
        progress=progress,
        journey_count=journey_count,
        lessons_done=lessons_done,
        lessons_total=lessons_total,
        overall_progress=overall_progress,
        others=others)


# LESSON GENERATOR
# TEMPORARY demo version. When the AI key is added, only this
# function changes. It must return a list of {"topic", "content"}.
def generate_lessons(title, prompt):
    return [
        {
            "topic": f"Introduction to {title}",
            "content": (
                f"(Demo notes) This lesson introduces {title}. "
                f"Your goal: {prompt}"
            ),
        },
        {
            "topic": "Key concepts",
            "content": f"(Demo notes) The main ideas you need to know in {title}.",
        },
        {
            "topic": "Worked examples",
            "content": f"(Demo notes) Step-by-step examples that show {title} in action.",
        },
        {
            "topic": "Practice and review",
            "content": f"(Demo notes) Questions and a summary to check your understanding of {title}.",
        },
    ]


# SAVE GENERATED LESSONS FOR A JOURNEY
def create_lessons_for_journey(conn, journey_id, title, prompt):
    for lesson in generate_lessons(title, prompt):
        conn.execute("""
            INSERT INTO lessons (journey_id, topic, content)
            VALUES (?, ?, ?)
        """, (journey_id, lesson["topic"], lesson["content"]))


# WRITE THE NOTES FOR ONE LESSON (returns True if it worked)
def write_notes(conn, lesson_id, journey_title, topic):
    answer = ai_answer(journey_title, topic)

    if not answer:
        return False

    conn.execute("""
        UPDATE lessons SET content = ? WHERE id = ?
    """, (answer, lesson_id))
    conn.commit()
    return True


# CREATE LEARNING JOURNEY (one field, first notes written right away)
@app.route("/create_journey", methods=["GET", "POST"])
def create_journey():
    if "user_id" not in session:
        return redirect("/login")

    if request.method == "POST":
        title = request.form["title"].strip()

        if not title:
            return redirect("/create_journey")

        conn = get_db()

        cursor = conn.execute("""
            INSERT INTO learning_journeys (user_id, title, prompt)
            VALUES (?, ?, ?)
        """, (session["user_id"], title, ""))
        journey_id = cursor.lastrowid

        # The journey's first topic is what the student typed
        cursor = conn.execute("""
            INSERT INTO lessons (journey_id, topic, content)
            VALUES (?, ?, NULL)
        """, (journey_id, title[:200]))
        lesson_id = cursor.lastrowid
        conn.commit()

        session["active_journey_id"] = journey_id

        if not write_notes(conn, lesson_id, title, title):
            flash("The AI is busy, so your notes are not ready yet. "
                  "Click Get notes to try again.")

        conn.close()
        return redirect(f"/journey/{journey_id}#lesson-{lesson_id}")

    return render_template("create_journey.html")

# OPEN (CONTINUE) A JOURNEY
@app.route("/journey/<int:journey_id>")
def open_journey(journey_id):
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    conn.row_factory = sqlite3.Row

    journey = conn.execute("""
        SELECT id, title, prompt, status
        FROM learning_journeys
        WHERE id = ? AND user_id = ?
    """, (journey_id, session["user_id"])).fetchone()

    if journey is None:
        conn.close()
        return redirect("/my_courses")

    lessons = conn.execute("""
        SELECT id, topic, content, done
        FROM lessons
        WHERE journey_id = ?
        ORDER BY id
    """, (journey_id,)).fetchall()

    #All follow-up messages for this journey's lessons
    chat_row = conn.execute("""
        SELECT lesson_messages.lesson_id, lesson_messages.role, 
               lesson_messages.text
        FROM lesson_messages
        JOIN lessons ON lessons.id = lesson_messages.lesson_id
        WHERE lessons.journey_id = ?
        ORDER BY lesson_messages.id
    """, (journey_id,)).fetchall()

    messages = {}
    for row in chat_row:
        messages.setdefault(row["lesson_id"], []).append(row)

    progress = journey_progress(conn, journey_id)
    done_count = sum(1 for lesson in lessons if lesson["done"])

    conn.close()

    session["active_journey_id"] = journey_id

    return render_template(
        "journey.html",
        journey=journey,
        lessons=lessons,
        messages=messages,
        progress=progress,
        done_count=done_count,
        total_count=len(lessons))

# ASK GEMINI
# Returns the answer text, or None if every attempt failed
def ask_gemini(instruction, question):
    if ai_client is None:
        return None

    for model in GEMINI_MODELS:
        for attempt in range(2):
            try:
                response = ai_client.models.generate_content(
                    model=model,
                    contents=question,
                    config=types.GenerateContentConfig(
                        system_instruction=instruction),
                )
                return response.text

            except Exception as e:
                print(f"AI error ({model}, try {attempt + 1}):", e)
                error_text = str(e)

                # Busy or rate-limited: wait a moment, then try again
                if "503" in error_text or "UNAVAILABLE" in error_text \
                        or "429" in error_text:
                    time.sleep(2)
                    continue

                # Any other error: move on to the next model
                break

    return None


# AI ANSWER (notes for a journey)
def ai_answer(journey_title, question):
    instruction = (
        "You are a friendly tutor on ReviseHub, a learning site for "
        f"university students. The student is studying: {journey_title}. "
        "Write clear study notes that answer their request, with simple "
        "examples. Use plain text only, short paragraphs, and no markdown "
        "include all necessary symbols."
    )
    return ask_gemini(instruction, question)


# STUDENT ADDS A TOPIC (the AI writes the notes straight away)
@app.route("/journey/<int:journey_id>/ask_lesson", methods=["POST"])
def ask_lesson(journey_id):
    if "user_id" not in session:
        return redirect("/login")

    topic = request.form.get("question", "").strip()

    conn = get_db()

    journey = conn.execute("""
        SELECT id, title FROM learning_journeys
        WHERE id = ? AND user_id = ?
    """, (journey_id, session["user_id"])).fetchone()

    if journey is None or not topic:
        conn.close()
        return redirect(f"/journey/{journey_id}")

    cursor = conn.execute("""
        INSERT INTO lessons (journey_id, topic, content)
        VALUES (?, ?, NULL)
    """, (journey_id, topic[:200]))
    lesson_id = cursor.lastrowid
    conn.commit()

    if not write_notes(conn, lesson_id, journey[1], topic):
        flash("The AI is busy, so the notes are not ready yet. "
              "Click Get notes to try again.")

    conn.close()
    return redirect(f"/journey/{journey_id}#lesson-{lesson_id}")

# GET NOTES FOR A TOPIC (the AI writes them)
@app.route("/lesson/<int:lesson_id>/notes", methods=["POST"])
def get_notes(lesson_id):
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()

    lesson = conn.execute("""
        SELECT lessons.id, lessons.journey_id, lessons.topic,
               lessons.content, learning_journeys.title
        FROM lessons
        JOIN learning_journeys
          ON learning_journeys.id = lessons.journey_id
        WHERE lessons.id = ? AND learning_journeys.user_id = ?
    """, (lesson_id, session["user_id"])).fetchone()

    if lesson is None:
        conn.close()
        return redirect("/my_courses")

    journey_id = lesson[1]

    # Only ask the AI if the notes don't exist yet
    if not lesson[3]:
        answer = ai_answer(lesson[4], lesson[2])

        if answer:
            conn.execute("""
                UPDATE lessons SET content = ? WHERE id = ?
            """, (answer, lesson_id))
            conn.commit()
        else:
            flash("The AI is unavailable right now. Please try again.")

    conn.close()
    return redirect(f"/journey/{journey_id}#lesson-{lesson_id}")

# BUILD THE CONVERSATION SO GEMINI REMEMBERS WHAT WAS SAID
def build_history(topic, notes, messages):
    contents = [
        types.Content(role="user", parts=[types.Part(text=topic)])
    ]

    if notes:
        contents.append(
            types.Content(role="model", parts=[types.Part(text=notes)]))

    for role, text in messages:
        contents.append(
            types.Content(role=role, parts=[types.Part(text=text)]))

    return contents


# FOLLOW-UP QUESTION INSIDE A LESSON
@app.route("/lesson/<int:lesson_id>/chat", methods=["POST"])
def lesson_chat(lesson_id):
    if "user_id" not in session:
        return jsonify({"error": "Please log in"}), 401

    data = request.get_json()
    message = data.get("message", "").strip()
    if not message:
        return jsonify({"error": "Empty message"}), 400

    conn = get_db()

    lesson = conn.execute("""
        SELECT lessons.topic, lessons.content, learning_journeys.title
        FROM lessons
        JOIN learning_journeys
          ON learning_journeys.id = lessons.journey_id
        WHERE lessons.id = ? AND learning_journeys.user_id = ?
    """, (lesson_id, session["user_id"])).fetchone()

    if lesson is None or not lesson[1]:
        conn.close()
        return jsonify({"error": "Lesson not found"}), 404

    earlier = conn.execute("""
        SELECT role, text FROM lesson_messages
        WHERE lesson_id = ?
        ORDER BY id
    """, (lesson_id,)).fetchall()

    history = build_history(lesson[0], lesson[1], earlier)
    history.append(
        types.Content(role="user", parts=[types.Part(text=message)]))

    instruction = (
        "You are a friendly tutor on ReviseHub, a learning site for "
        f"university students. The student is studying: {lesson[2]}. "
        "You are continuing a conversation about one lesson. Answer their "
        "latest message clearly, with simple examples, and keep it short. "
        "Use plain text only, with no markdown symbols such as ** or #."
    )

    answer = ask_gemini(instruction, history)

    if answer is None:
        conn.close()
        return jsonify(
            {"answer": "Sorry, the AI is unavailable right now. "
                       "Please try again."}), 500

    conn.execute("""
        INSERT INTO lesson_messages (lesson_id, role, text)
        VALUES (?, 'user', ?)
    """, (lesson_id, message))
    conn.execute("""
        INSERT INTO lesson_messages (lesson_id, role, text)
        VALUES (?, 'model', ?)
    """, (lesson_id, answer))
    conn.commit()
    conn.close()

    return jsonify({"answer": answer})

# ADD A LESSON TO A JOURNEY (kept until the journey page is updated)
@app.route("/journey/<int:journey_id>/add_lesson", methods=["POST"])
def add_lesson(journey_id):
    if "user_id" not in session:
        return redirect("/login")

    topic = request.form["topic"].strip()
    content = request.form.get("content", "").strip()

    conn = get_db()

    journey = conn.execute("""
        SELECT id FROM learning_journeys
        WHERE id = ? AND user_id = ?
    """, (journey_id, session["user_id"])).fetchone()

    if journey is not None and topic:
        conn.execute("""
            INSERT INTO lessons (journey_id, topic, content)
            VALUES (?, ?, ?)
        """, (journey_id, topic, content))
        conn.commit()

    conn.close()
    return redirect(f"/journey/{journey_id}")


# MARK A LESSON DONE / NOT DONE
@app.route("/lesson/<int:lesson_id>/toggle", methods=["POST"])
def toggle_lesson(lesson_id):
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()

    lesson = conn.execute("""
        SELECT lessons.id, lessons.journey_id, lessons.done
        FROM lessons
        JOIN learning_journeys
          ON learning_journeys.id = lessons.journey_id
        WHERE lessons.id = ? AND learning_journeys.user_id = ?
    """, (lesson_id, session["user_id"])).fetchone()

    if lesson is None:
        conn.close()
        return redirect("/my_courses")

    new_value = 0 if lesson[2] else 1

    conn.execute("""
        UPDATE lessons SET done = ? WHERE id = ?
    """, (new_value, lesson_id))
    conn.commit()
    conn.close()

    return redirect(f"/journey/{lesson[1]}#lesson-{lesson_id}")


# DELETE LEARNING JOURNEY
@app.route("/delete_journey/<int:journey_id>", methods=["POST"])
def delete_journey(journey_id):
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    conn.execute("""
        DELETE FROM learning_journeys
        WHERE id = ? AND user_id = ?
    """, (journey_id, session["user_id"]))
    conn.commit()
    conn.close()

    if session.get("active_journey_id") == journey_id:
        session.pop("active_journey_id", None)

    return redirect("/my_courses")


# MY COURSES
@app.route("/my_courses")
def my_courses():
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    conn.row_factory = sqlite3.Row

    journeys = conn.execute("""
        SELECT * FROM learning_journeys
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
    """, (session["user_id"],)).fetchall()

    conn.close()

    return render_template("my_courses.html", journeys=journeys)


# PROFILE PHOTO HELPERS
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}


def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


# PROFILE PAGE
@app.route("/profile")
def profile():
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    conn.row_factory = sqlite3.Row

    user = conn.execute("""
        SELECT id, username, email, role, full_name, course, bio, photo
        FROM users
        WHERE id = ?
    """, (session["user_id"],)).fetchone()

    journey_count = conn.execute("""
        SELECT COUNT(*) FROM learning_journeys
        WHERE user_id = ?
    """, (session["user_id"],)).fetchone()[0]

    conn.close()

    if user is None:
        session.clear()
        return redirect("/login")

    return render_template(
        "profile.html",
        user=user,
        journey_count=journey_count)


# UPDATE PROFILE DETAILS
@app.route("/profile/update", methods=["POST"])
def update_profile():
    if "user_id" not in session:
        return redirect("/login")

    full_name = request.form.get("full_name", "").strip()
    course = request.form.get("course", "").strip()
    bio = request.form.get("bio", "").strip()

    conn = get_db()
    conn.execute("""
        UPDATE users
        SET full_name = ?, course = ?, bio = ?
        WHERE id = ?
    """, (full_name, course, bio, session["user_id"]))
    conn.commit()
    conn.close()

    return redirect("/profile")


# PHOTO TOO LARGE
@app.errorhandler(413)
def too_large(e):
    flash("That photo is too large. Please choose one under 8 MB.")
    return redirect("/profile")


# UPLOAD PROFILE PHOTO
@app.route("/profile/photo", methods=["POST"])
def upload_photo():
    if "user_id" not in session:
        return redirect("/login")

    file = request.files.get("photo")

    if not file or not file.filename:
        flash("Please choose a photo first.")
        return redirect("/profile")

    if not allowed_file(file.filename):
        flash("Unsupported file type. Use PNG, JPG, JPEG, GIF or WEBP.")
        return redirect("/profile")

    extension = file.filename.rsplit(".", 1)[1].lower()
    filename = f"user_{session['user_id']}_{uuid.uuid4().hex[:8]}.{extension}"
    file.save(os.path.join(app.config["UPLOAD_FOLDER"], filename))

    conn = get_db()
    old = conn.execute(
        "SELECT photo FROM users WHERE id = ?",
        (session["user_id"],)).fetchone()

    conn.execute(
        "UPDATE users SET photo = ? WHERE id = ?",
        (filename, session["user_id"]))
    conn.commit()
    conn.close()

    # Remove the previous photo file
    if old and old[0]:
        old_path = os.path.join(app.config["UPLOAD_FOLDER"], old[0])
        if os.path.exists(old_path):
            os.remove(old_path)

    flash("Photo updated.")
    return redirect("/profile")

# SEARCH A STUDENT'S JOURNEYS, TOPICS AND NOTES
@app.route("/search")
def search():
    if "user_id" not in session:
        return redirect("/login")

    q = request.args.get("q", "").strip()
    results = []

    if q:
        # Treat % and _ typed by the student as normal characters
        safe = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{safe}%"

        conn = get_db()
        rows = conn.execute("""
            SELECT lessons.id, lessons.topic, lessons.content,
                   learning_journeys.id, learning_journeys.title
            FROM lessons
            JOIN learning_journeys
              ON learning_journeys.id = lessons.journey_id
            WHERE learning_journeys.user_id = ?
              AND (lessons.topic LIKE ? ESCAPE '\\'
                   OR lessons.content LIKE ? ESCAPE '\\'
                   OR learning_journeys.title LIKE ? ESCAPE '\\')
            ORDER BY learning_journeys.id DESC, lessons.id
            LIMIT 30
        """, (session["user_id"], like, like, like)).fetchall()
        conn.close()

        for lesson_id, topic, content, journey_id, journey_title in rows:
            snippet = ""

            if content:
                position = content.lower().find(q.lower())

                if position == -1:
                    snippet = content[:140]
                else:
                    start = max(0, position - 50)
                    snippet = content[start:start + 160]
                    if start > 0:
                        snippet = "..." + snippet

                snippet = snippet.replace("\n", " ")

            results.append({
                "lesson_id": lesson_id,
                "topic": topic,
                "snippet": snippet,
                "journey_id": journey_id,
                "journey_title": journey_title,
            })

    return render_template("search.html", q=q, results=results)

# DELETE ACCOUNT (needs the password, removes everything)
@app.route("/profile/delete", methods=["POST"])
def delete_account():
    if "user_id" not in session:
        return redirect("/login")

    password = request.form.get("password", "")

    conn = get_db()

    user = conn.execute("""
        SELECT password, photo FROM users WHERE id = ?
    """, (session["user_id"],)).fetchone()

    if user is None:
        conn.close()
        session.clear()
        return redirect("/")

    if not check_password_hash(user[0], password):
        conn.close()
        flash("Wrong password. Your account was not deleted.")
        return redirect("/profile")

    # Lessons and their chats are removed along with each journey
    conn.execute("""
        DELETE FROM learning_journeys WHERE user_id = ?
    """, (session["user_id"],))
    conn.execute("""
        DELETE FROM users WHERE id = ?
    """, (session["user_id"],))
    conn.commit()
    conn.close()

    # Remove the profile photo file
    if user[1]:
        photo_path = os.path.join(app.config["UPLOAD_FOLDER"], user[1])
        if os.path.exists(photo_path):
            os.remove(photo_path)

    session.clear()
    return redirect("/")

# LOGOUT
@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


# AI TUTOR (chat on the dashboard)
@app.route("/ask", methods=["POST"])
def ask():
    data = request.get_json()
    question = data.get("question", "").strip()
    if not question:
        return jsonify({"error": "Empty question"}), 400

    instruction = (
        "You are a friendly tutor for university students. Explain "
        "clearly with simple examples and keep answers short. Use plain "
        "text only, with no markdown symbols such as ** or #."
    )
    answer = ask_gemini(instruction, question)

    if answer is None:
        return jsonify(
            {"answer": "Sorry, the AI is unavailable right now."}), 500

    return jsonify({"answer": answer})

if __name__ == "__main__":
    app.run(debug=True)