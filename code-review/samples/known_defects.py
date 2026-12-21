"""已知缺陷样本 —— 用于验收「机械规则对已知缺陷样本必须非零退出」。

每条都命中 hygiene_check.py 的一条规则；这不是可运行代码，只供 AST 扫描。
"""

API_KEY = "sk-test-1234567890abcdef"  # H004 hardcoded secret


def swallow():
    try:
        open("missing.txt")
    except:  # H001 bare except
        pass  # H002 swallowed


def fail_open():
    try:
        risky()
    except Exception:  # H003 fail-open
        return True


def mutable_default(items=[]):  # H005 mutable default
    items.append(1)
    return items


def uses_eval(text):
    return eval(text)  # H006 eval


def compares_none(value):
    return value == None  # H008 None compare


def shell(cmd):
    import subprocess

    subprocess.run(cmd, shell=True)  # H007 shell=True
