"""Check whether automatic Windows sign-in (Sysinternals Autologon) is configured.

Reads only the Winlogon registry values; never reads or prints a password.
The LSA secret itself is readable only by SYSTEM, so its presence is inferred:
Autologon writes AutoAdminLogon=1 + DefaultUserName and keeps the password out of
the plain-text DefaultPassword value.

Usage: python D:/Kai/scripts/autologon_check.py   (exit 0 = on, 1 = off/unsafe)
"""
import sys
import winreg

KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"


def _get(k, name):
    try:
        return winreg.QueryValueEx(k, name)[0]
    except FileNotFoundError:
        return None


def main():
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, KEY, 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
        auto = _get(k, "AutoAdminLogon")
        user = _get(k, "DefaultUserName")
        domain = _get(k, "DefaultDomainName")
        plain = _get(k, "DefaultPassword")
        count = _get(k, "AutoLogonCount")
    print(f"AutoAdminLogon={auto!r} DefaultUserName={user!r} DefaultDomainName={domain!r}")
    if plain:
        print("WARNING: plain-text DefaultPassword is set in the registry (unsafe)")
        return 1
    if count is not None:
        print(f"WARNING: AutoLogonCount={count} - autologon will stop after that many sign-ins")
    if str(auto) == "1" and user:
        print("AUTOLOGON_ON (password kept as an encrypted LSA secret)")
        return 0
    print("AUTOLOGON_OFF")
    return 1


if __name__ == "__main__":
    sys.exit(main())
