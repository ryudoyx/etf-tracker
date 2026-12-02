"""行情供应商隔离进程；上层可限时终止，避免网络请求卡住整个策略锁。"""
import contextlib
import io
import json
import sys


def main():
    import akshare as ak
    with contextlib.redirect_stdout(io.StringIO()):
        if sys.argv[1] == "contract":
            result = str(ak.match_main_contract(symbol="cffex"))
        else:
            frame = ak.futures_zh_minute_sina(symbol=sys.argv[2], period="1")
            result = frame.to_dict("records")
    print(json.dumps(result, ensure_ascii=False, default=str, allow_nan=False))


if __name__ == "__main__":
    main()
