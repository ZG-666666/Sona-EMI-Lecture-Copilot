r"""LectureLens 商业化日常运维脚本（批量生成兑换码 / 手动加点 / 营收统计）。

示例用法（Windows PowerShell）：
  & "D:\x\python3.10\python.exe" scripts/manage_billing.py gen-codes --points 300 --count 10 --price 3.0 --batch seed_v2 --csv data/redeem_codes_initial.csv
  & "D:\x\python3.10\python.exe" scripts/manage_billing.py grant --email zanggao@cuhk.edu.cn --points 500
  & "D:\x\python3.10\python.exe" scripts/manage_billing.py stats
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lecturelens.billing import BillingManager  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="LectureLens 商业化后台管理工具")
    parser.add_argument("--db", default=str(ROOT / "data" / "lecturelens.db"), help="SQLite 数据库路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("gen-codes", help="批量生成兑换码")
    p_gen.add_argument("--points", type=int, required=True, help="每个兑换码包含点数")
    p_gen.add_argument("--count", type=int, default=10, help="生成数量")
    p_gen.add_argument("--price", type=float, default=0.0, help="对应面值（元）")
    p_gen.add_argument("--batch", default="manual", help="批次标签")
    p_gen.add_argument("--csv", default="", help="可选：同时导出 CSV 文件路径")

    p_grant = sub.add_parser("grant", help="给指定邮箱用户手动赠点/补单")
    p_grant.add_argument("--email", required=True, help="用户邮箱")
    p_grant.add_argument("--points", type=float, required=True, help="增加点数")
    p_grant.add_argument("--reason", default="管理员手动赠点", help="流水备注")

    sub.add_parser("stats", help="查看营收与点数消耗汇总")

    args = parser.parse_args()
    mgr = BillingManager(Path(args.db))

    if args.cmd == "gen-codes":
        items = mgr.create_redeem_codes(
            points=args.points,
            count=args.count,
            price_cny=args.price,
            batch_tag=args.batch,
        )
        for it in items:
            print(f"{it['code']}\t{it['points']}点\t¥{it['price_cny']}")
        if args.csv:
            csv_path = Path(args.csv)
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=["code", "points", "price_cny", "batch_tag"])
                writer.writeheader()
                for it in items:
                    writer.writerow(
                        {
                            "code": it["code"],
                            "points": it["points"],
                            "price_cny": it["price_cny"],
                            "batch_tag": it["batch_tag"],
                        }
                    )
            print(f"已导出 {len(items)} 个兑换码至: {csv_path}")
        return 0

    if args.cmd == "grant":
        res = mgr.admin_grant_points(args.email, args.points, reason=args.reason)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "stats":
        print(json.dumps(mgr.get_billing_summary(), ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
