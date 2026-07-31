import importlib.util
spec=importlib.util.spec_from_file_location('erongo_portal','erongo_portal.py')
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
conn=module.get_database_connection()
cur=conn.cursor()
try:
    schema = conn.database if hasattr(conn,'database') else 'erongo_portal'
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema=%s", (schema,))
    rows=cur.fetchall()
    print('tables:', rows)
finally:
    cur.close()
    conn.close()
