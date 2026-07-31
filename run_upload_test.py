import io
import os
import sqlite3
from urllib.parse import urlparse

import erongo_portal

# helper to get counts
def sqlite_count():
    if not os.path.exists('erongo_portal.sqlite'):
        return None
    con = sqlite3.connect('erongo_portal.sqlite')
    cur = con.cursor()
    try:
        cur.execute('SELECT count(*) FROM portal_uploads')
        return cur.fetchone()[0]
    except Exception:
        return None
    finally:
        con.close()


def mysql_count():
    db_url = erongo_portal.app.config.get('DATABASE_URL')
    if not db_url:
        return None
    parsed = urlparse(db_url)
    try:
        import pymysql
        conn = pymysql.connect(host=parsed.hostname, user=parsed.username, password=parsed.password, port=parsed.port, db=parsed.path.lstrip('/'), charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor, connect_timeout=5)
        cur = conn.cursor()
        cur.execute('SELECT count(*) AS cnt FROM portal_uploads')
        v = cur.fetchone()['cnt']
        conn.close()
        return v
    except Exception as e:
        return f"err:{e}"


print('before sqlite count=', sqlite_count())
print('before mysql count=', mysql_count())

# create a fake uploaded file
class FakeUpload:
    def __init__(self, name, data=b'fake-image-bytes'):
        self.filename = name
        self._data = data
        self.stream = io.BytesIO(data)
    def save(self, path):
        with open(path, 'wb') as f:
            f.write(self._data)
    def read(self):
        return self._data

f = FakeUpload('test_upload_from_script.png', b'test-bytes-123')
# call save_uploaded_image
url = erongo_portal.save_uploaded_image(f, fallback_url=None)
print('save_uploaded_image returned:', url)

print('after sqlite count=', sqlite_count())
print('after mysql count=', mysql_count())
