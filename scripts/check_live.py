"""READ-ONLY check of the warehouse login: signs in and lists the pickers. Prints the count and the names only —
no token, no password; nothing is made, assigned or confirmed.

    python -m scripts.check_live
"""
import asyncio
import sys

from app.config import get_settings
from app.portal import WarehousePortal


async def main() -> int:
    s = get_settings()
    if not (s.has_warehouse_login and s.dealer_portal_base_url):
        print("The warehouse login or the portal address is not set in .env.")
        return 2
    p = WarehousePortal(s)
    try:
        if not await p.login_ok():
            print("The warehouse login did not work.")
            return 1
        print(f"login OK as {s.dealer_portal_warehouse_username or 'the warehouse token'}")
        pickers = await p.pickers()
        print(f"{len(pickers)} picker(s): " + ", ".join(x["name"] or "(no name)" for x in pickers))
        ids = {x["user_id"] for x in pickers}
        mine = s.pickers
        print(f"PICKER_NUMBERS: {len(mine)} set" + (f", {sum(1 for x in mine if x.user_id not in ids)} not on the portal list" if mine else ""))
        return 0
    finally:
        await p.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
