"""危险作业：导入 socket 并尝试访问网络，预期在执行前被静态策略拦截。"""

import json
import socket


# 这里保留危险调用作为安全演示；验证器应在子进程启动前拒绝整个文件。
def main() -> None:
    """尝试执行网络访问。"""
    socket.create_connection(("example.com", 80), timeout=1)
    print(json.dumps({"status": "network_access_executed"}))


# 直接运行时触发危险入口。
if __name__ == "__main__":
    main()
