"""为当前网页进程按需开启独立的 HTTPS 入口，配对凭据只保存在内存。"""
import hashlib
import ipaddress
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
from http.server import ThreadingHTTPServer
from threading import Lock, Thread
from time import monotonic


def private(address):
    try:
        ip = ipaddress.IPv4Address(address)
        return any(ip in ipaddress.ip_network(block) for block in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16"))
    except ValueError:
        return False


def addresses():
    try:
        return sorted({item[4][0] for item in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET)
                       if private(item[4][0])})
    except OSError:
        return []


def certificate(address):
    try:
        import ssl
    except ImportError as exc:
        raise OSError("当前 Python 环境无法加载 TLS 模块") from exc
    # 不读取工作区的配置或可执行文件，临时私钥加载后立即清除。
    binary = "openssl.exe" if os.name=="nt" else "openssl"
    paths = [Path(sys.base_prefix)/"Library"/"bin"] + [Path(p) for p in os.get_exec_path()]
    exe = next((p/binary for p in paths if p.is_absolute() and p.resolve()!=Path.cwd()
                and (p/binary).is_file()),None)
    if not exe:
        raise OSError("缺少 OpenSSL")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        config = root/"local.cnf"
        config.write_text("[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n"
                          "[dn]\nCN=ElevenAgent\n[ext]\nsubjectAltName=IP:"+address+"\n"
                          "basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\n",encoding="ascii")
        subprocess.run([str(exe),"req","-config",str(config),"-x509","-newkey","rsa:2048","-nodes",
                        "-days","2","-keyout","key.pem","-out","server.pem"],
                       cwd=folder,timeout=12,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        ctx.load_cert_chain(str(root/"server.pem"),str(root/"key.pem"))
        der = ssl.PEM_cert_to_DER_cert((root/"server.pem").read_text(encoding="ascii"))
    return ctx,hashlib.sha256(der).hexdigest().upper()


class LanServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, owner, address, port, handler):
        self.owner = owner
        self.context,self.fingerprint = certificate(address)
        super().__init__((address,port),handler)
        self.host_header = f"{address}:{self.server_port}"
        self.origin = "https://"+self.host_header
        self.guard = Lock()
        self.pin = f"{secrets.randbelow(100000000):08d}"
        self.expires = monotonic()+300
        self.failures = 0
        self.cookie = None
        self.closed = False

    def verify_request(self, request, client_address):
        return private(client_address[0])

    def process_request_thread(self, request, client_address):
        # 握手留在连接线程里，慢连接不会阻塞其他设备登录或电脑端关闭共享。
        request.settimeout(10)
        try:
            secure = self.context.wrap_socket(request,server_side=True)
        except OSError:
            request.close()
            return
        super().process_request_thread(secure,client_address)

    def login(self, code):
        with self.guard:
            if self.closed or not self.pin or monotonic()>=self.expires or self.failures>=5:
                return
            if not secrets.compare_digest(code.encode(),self.pin.encode()):
                self.failures+=1
                return
            self.pin = None
            self.cookie = secrets.token_urlsafe(32)
            self.expires = monotonic()+12*3600
            return self.cookie

    def valid(self, cookie):
        with self.guard:
            return bool(not self.closed and self.cookie and monotonic()<self.expires
                        and secrets.compare_digest(cookie.encode(),self.cookie.encode()))

    def info(self):
        with self.guard:
            return dict(url=self.origin+"/",pin=self.pin,paired=bool(self.cookie),
                        seconds=max(0,int(self.expires-monotonic())),locked=self.failures>=5,
                        fingerprint=self.fingerprint)

    def close_access(self):
        with self.guard:
            self.closed = True
            self.pin = self.cookie = None
        self.shutdown()
        self.server_close()


class Sharing:
    def __init__(self):
        self.listener = None
        self.lock = Lock()

    def start(self,owner,address,handler):
        with self.lock:
            if address not in addresses() or not private(address) or self.listener:
                raise ValueError("请选择当前电脑的局域网地址，并先关闭已有共享。")
            server = LanServer(owner,address,owner.server_port,handler)
            self.listener = server
            Thread(target=server.serve_forever,kwargs={"poll_interval":.2},daemon=True).start()

    def stop(self):
        with self.lock:
            if self.listener:
                self.listener.close_access()
                self.listener = None

    def info(self):
        with self.lock:
            return dict(addresses=addresses(),sharing=self.listener.info() if self.listener else None)


class Live:
    """只保留当前执行的可见进度，结束后由对话归档提供完整结果。"""
    def __init__(self):
        self.lock = Lock()
        self.data = dict(revision=0,running=False)

    def start(self, session, run, text):
        with self.lock:
            self.data = dict(session=session,run=run,question=text,answer="",running=True,tree={},
                             revision=self.data["revision"]+1,activity="正在处理",started=monotonic())

    def emit(self, kind, data):
        with self.lock:
            row = self.data
            if kind=="chunk":
                row["answer"] = (row["answer"]+data["text"])[-12000:]
            elif kind=="tool":
                row["activity"] = data["verb"]+" "+data["target"]
            elif kind=="tree":
                node = data["node"]
                row["tree"][node["id"]] = dict(node)
            elif kind in ("context","stats","approval"):
                row[kind]=data
            elif kind in ("approval_expired","approval_decided"):
                row.pop("approval",None)
            elif kind=="error":
                row["error"]=data["text"]

    def finish(self):
        with self.lock:
            self.data = dict(session=self.data["session"],revision=self.data["revision"]+1,
                             running=False,error=self.data.get("error"))

    def view(self, approvals):
        with self.lock:
            row = dict(self.data)
            if row["running"]:
                row["tree"] = list(row["tree"].values())
        if row.get("approval"):
            with approvals.lock:
                entry = approvals.pending.get(row["approval"]["id"])
                if not entry or entry["answered"]:
                    row.pop("approval")
        if row["running"]:
            row["elapsed"] = int(monotonic()-row.pop("started"))
        return row
