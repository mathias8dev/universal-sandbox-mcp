"""Local opt-in periodic repair; no public endpoint or self-updating code."""
from .admin import request
if __name__=='__main__':
    print(request('/run/universal-sandbox-admin/admin.sock','watchdog'))
