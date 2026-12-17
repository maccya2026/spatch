import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import urllib.parse
import urllib.request
import uuid
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 【デプロイ対応】Renderの永続ディスクに対応させる設定
if os.path.exists("/data"):
    DB_FILE = "/data/spatch.db"
    UPLOAD_DIR = "/data/uploads"
else:
    DB_FILE = "spatch.db"
    UPLOAD_DIR = "uploads"

os.makedirs(UPLOAD_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ALLOWED_ROLES = {"landlord", "player"}


def get_conn():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def hash_password(password: str, salt: str | None = None) -> str:
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"pbkdf2${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> tuple[bool, bool]:
    """(一致したか, 旧平文形式からの移行が必要か) を返す"""
    if stored_hash.startswith("pbkdf2$"):
        parts = stored_hash.split("$")
        if len(parts) != 3:
            return False, False
        _, salt, expected = parts
        actual = hash_password(password, salt).split("$")[2]
        return hmac.compare_digest(actual, expected), False
    # 旧平文データとの互換（ログイン成功時にハッシュへ移行）
    return hmac.compare_digest(password, stored_hash), True


def save_uploaded_image(image: UploadFile, content: bytes) -> str:
    ext = os.path.splitext(image.filename or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="アップロードできる画像は jpg / jpeg / png / webp / gif のみです。",
        )
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="画像サイズは5MB以下にしてください。")
    saved_filename = f"{uuid.uuid4().hex}{ext}"
    file_path = os.path.join(UPLOAD_DIR, saved_filename)
    with open(file_path, "wb") as f:
        f.write(content)
    return f"/uploads/{saved_filename}"


def get_lat_lng(address: str):
    try:
        zenkaku = "０１２３４５６７８９－ー"
        hankaku = "0123456789--"
        trans_table = str.maketrans(zenkaku, hankaku)
        clean_address = address.translate(trans_table).strip("- ")
        clean_address = re.sub(
            r"(ビル|マンション|アパート|コーポ|ハイツ|メゾン|シャトー|室|階).*$",
            "",
            clean_address,
        ).strip("- ")

        encoded_address = urllib.parse.quote(clean_address)
        url = f"https://msearch.gsi.go.jp/address-search/AddressSearch?q={encoded_address}"

        req = urllib.request.Request(url, headers={"User-Agent": "spatch-app-v2.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
            if data and len(data) > 0:
                lon, lat = data[0]["geometry"]["coordinates"]
                return lat, lon
    except Exception as e:
        print(f"住所検索エラー: {e}")
    return 35.1208, 137.1393


def init_db():
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE,
                password TEXT,
                role TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS spaces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                landlord_id INTEGER,
                title TEXT,
                address TEXT,
                size_sqft TEXT,
                price_monthly TEXT,
                status TEXT,
                latitude REAL,
                longitude REAL,
                image_url TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                space_id INTEGER,
                sender_id INTEGER,
                text TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


init_db()


# --- ユーザー・ログインAPI ---
@app.post("/api/signup")
def signup(email: str = Form(...), password: str = Form(...), role: str = Form(...)):
    email = email.strip().lower()
    if role not in ALLOWED_ROLES:
        raise HTTPException(status_code=400, detail="無効なロールです。")
    if len(password) < 4:
        raise HTTPException(status_code=400, detail="パスワードは4文字以上にしてください。")

    pw_hash = hash_password(password)
    with get_conn() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (email, password, role) VALUES (?, ?, ?)",
                (email, pw_hash, role),
            )
            conn.commit()
            user_id = cur.lastrowid
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=400, detail="このメールアドレスは既に登録されています。")
    return {"message": "ユーザー登録が成功しました！", "user_id": user_id, "role": role, "email": email}


@app.post("/api/login")
def login(email: str = Form(...), password: str = Form(...)):
    email = email.strip().lower()
    with get_conn() as conn:
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user is None:
            raise HTTPException(status_code=400, detail="メールアドレスまたはパスワードが間違っています。")
        ok, needs_rehash = verify_password(password, user["password"])
        if not ok:
            raise HTTPException(status_code=400, detail="メールアドレスまたはパスワードが間違っています。")
        if needs_rehash:
            conn.execute(
                "UPDATE users SET password = ? WHERE id = ?",
                (hash_password(password), user["id"]),
            )
            conn.commit()
    return {"message": "ログイン成功！", "user_id": user["id"], "role": user["role"], "email": user["email"]}


@app.post("/api/users/switch-role")
def switch_role(user_id: int = Form(...), new_role: str = Form(...)):
    if new_role not in ALLOWED_ROLES:
        raise HTTPException(status_code=400, detail="無効なロールです。")
    with get_conn() as conn:
        cur = conn.execute("UPDATE users SET role = ? WHERE id = ?", (new_role, user_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="ユーザーが見つかりません。")
        conn.commit()
    return {"message": f"役割を {new_role} に切り替えました。", "role": new_role}


# --- 土地に関するAPI ---
@app.get("/api/spaces")
def get_all_spaces():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM spaces ORDER BY id DESC").fetchall()
    return [dict(row) for row in rows]


@app.get("/api/spaces/search")
def search_spaces(keyword: str):
    search_keyword = f"%{keyword.strip()}%"
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM spaces WHERE (address LIKE ? OR title LIKE ?) ORDER BY id DESC",
            (search_keyword, search_keyword),
        ).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/spaces")
async def create_space(
    title: str = Form(...),
    address: str = Form(...),
    size_sqft: str = Form(...),
    price_monthly: str = Form(...),
    landlord_id: int = Form(...),
    image: UploadFile = File(None),
):
    image_url = ""
    if image and image.filename:
        content = await image.read()
        if content:
            image_url = save_uploaded_image(image, content)

    lat, lng = get_lat_lng(address)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO spaces (landlord_id, title, address, size_sqft, price_monthly, status, latitude, longitude, image_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (landlord_id, title.strip(), address.strip(), size_sqft.strip(), price_monthly.strip(), "募集中", lat, lng, image_url),
        )
        conn.commit()
    return {"message": "土地の登録が成功しました！"}


@app.post("/api/spaces/{space_id}/update-image")
async def update_space_image(
    space_id: int,
    landlord_id: int = Form(...),
    image: UploadFile = File(...),
):
    content = await image.read()
    with get_conn() as conn:
        space = conn.execute("SELECT landlord_id FROM spaces WHERE id = ?", (space_id,)).fetchone()
        if not space:
            raise HTTPException(status_code=404, detail="土地が見つかりません。")
        if space["landlord_id"] != landlord_id:
            raise HTTPException(status_code=403, detail="自分以外の土地の写真を変更することはできません。")

        image_url = save_uploaded_image(image, content)
        conn.execute("UPDATE spaces SET image_url = ? WHERE id = ?", (image_url, space_id))
        conn.commit()

    return {"message": "写真を新しく追加・更新しました！", "image_url": image_url}


@app.delete("/api/spaces/{space_id}")
def delete_space(space_id: int, landlord_id: int = Form(...)):
    with get_conn() as conn:
        space = conn.execute("SELECT landlord_id FROM spaces WHERE id = ?", (space_id,)).fetchone()
        if not space:
            raise HTTPException(status_code=404, detail="指定された土地が見つかりません。")
        if space["landlord_id"] != landlord_id:
            raise HTTPException(status_code=403, detail="自分以外の土地を削除することはできません。")
        conn.execute("DELETE FROM messages WHERE space_id = ?", (space_id,))
        conn.execute("DELETE FROM spaces WHERE id = ?", (space_id,))
        conn.commit()
    return {"message": "土地情報を削除しました。"}


# --- チャットに関するAPI ---
@app.get("/api/messages/{space_id}")
def get_messages(space_id: int):
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT m.*, u.email as sender_email
            FROM messages m
            JOIN users u ON m.sender_id = u.id
            WHERE m.space_id = ?
            ORDER BY m.timestamp ASC
            """,
            (space_id,),
        ).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/messages")
def send_message(space_id: int = Form(...), sender_id: int = Form(...), text: str = Form(...)):
    text = text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="メッセージが空です。")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO messages (space_id, sender_id, text) VALUES (?, ?, ?)",
            (space_id, sender_id, text),
        )
        conn.commit()
    return {"message": "メッセージを送信しました！"}