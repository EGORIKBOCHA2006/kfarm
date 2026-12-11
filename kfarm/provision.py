import base64
import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .db import connect, event
from urllib.parse import urlsplit

from .config import ssh_networks, worker_endpoint
from .domain import origin

DEPLOY = Path(__file__).parent.parent / "deploy"


def validate(data):
    host = ipaddress.ip_address(data.host)
    if isinstance(host, ipaddress.IPv6Address) and host.ipv4_mapped:
        host = host.ipv4_mapped
    networks = ssh_networks()
    if host.is_loopback or host.is_link_local or host.is_multicast or host.is_unspecified:
        raise ValueError("IP запрещён политикой SSH")
    if not any(host in network for network in networks):
        raise ValueError("IP вне разрешённой сети SSH")
    if not re.fullmatch(r"(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/]+={0,2}", data.host_key):
        raise ValueError("Требуется открытый ключ SSH-сервера из доверенного источника")
    algorithm, encoded = data.host_key.split()
    try:
        blob = base64.b64decode(encoded, validate=True)
        length = int.from_bytes(blob[:4], "big")
        if blob[4:4+length] != algorithm.encode():
            raise ValueError
    except ValueError as error:
        raise ValueError("Некорректный открытый ключ SSH-сервера") from error
    if data.auth == "key" and not re.fullmatch(r"-----BEGIN (?:OPENSSH|RSA|EC) PRIVATE KEY-----\r?\n"
                                               r"[A-Za-z0-9+\/=\r\n]+"
                                               r"-----END (?:OPENSSH|RSA|EC) PRIVATE KEY-----\s*", data.credential):
        raise ValueError("Требуется поддерживаемый приватный ключ SSH")
    if data.auth == "password" and (len(data.credential) > 1024 or any(c in data.credential for c in "\0\r\n")):
        raise ValueError("Недопустимый формат SSH-пароля")
    public = origin(os.environ["PUBLIC_ORIGIN"], allow_http=os.getenv("KFARM_HTTP") == "1")
    if not worker_endpoint(public):
        raise ValueError("Укажите адрес координатора, доступный удалённым ВМ")
    if str(host) == urlsplit(public).hostname:
        raise ValueError("Агент должен быть на отдельной ВМ")
    return str(host)


def provision(worker_id, data, host, agent_token):
    status, code = "configured", None
    try:
        with TemporaryDirectory(prefix="kfarm-ssh-", dir="/dev/shm") as directory:
            tmp = Path(directory)
            host_file = tmp / "known_hosts"
            known_host = host if data.ssh_port == 22 else f"[{host}]:{data.ssh_port}"
            host_file.write_text(f"{known_host} {data.host_key}\n")
            inventory = {
                "ansible_host": host, "ansible_user": data.ssh_user, "ansible_port": data.ssh_port,
                "ansible_ssh_common_args": f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={host_file}"
                                           " -o GlobalKnownHostsFile=/dev/null -o ForwardAgent=no"
                                           " -o IdentitiesOnly=yes -o ConnectTimeout=10",
            }
            if data.auth == "key":
                key = tmp / "ssh_key"
                key.write_text(data.credential.strip() + "\n")
                key.chmod(0o600)
                inventory["ansible_ssh_private_key_file"] = str(key)
            text = "all:\n  hosts:\n    target:\n"
            text += "".join(f"      {key}: {json.dumps(value)}\n" for key, value in inventory.items())
            if data.auth == "password":
                text += f"      ansible_password: !unsafe {json.dumps(data.credential)}\n"
                text += f"      ansible_become_password: !unsafe {json.dumps(data.credential)}\n"
            (tmp / "inventory.yml").write_text(text)
            config = {
                "kfarm_worker_id": str(worker_id), "kfarm_worker_token": agent_token,
                "kfarm_origin": origin(os.environ["PUBLIC_ORIGIN"], allow_http=os.getenv("KFARM_HTTP") == "1"),
                "kfarm_catalog_origin": origin(os.environ["CATALOG_ORIGIN"]),
                "kfarm_storage_path": data.storage_path, "kfarm_threads": 128,
                "kfarm_src": str(DEPLOY.parent / "kfarm"),
            }
            ca_path = os.getenv("KFARM_AGENT_CA")
            if ca_path:
                config["kfarm_ca_pem"] = Path(ca_path).read_text()
            (tmp / "vars.json").write_text(json.dumps(config))
            rc = subprocess.run(
                ["ansible-playbook", "-i", str(tmp / "inventory.yml"), str(DEPLOY / "agent.yml"),
                 "--extra-vars", "@" + str(tmp / "vars.json")],
                cwd=tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, check=False,
                env={"PATH": os.environ["PATH"], "HOME": str(tmp), "LANG": "C.UTF-8",
                     "ANSIBLE_HOST_KEY_CHECKING": "True",
                     "ANSIBLE_SSH_ARGS": f"-F /dev/null -o ControlMaster=auto -o ControlPersist=15s -o ControlPath={tmp}/ssh-%C",
                     "ANSIBLE_PIPELINING": "True",
                     "ANSIBLE_NOCOLOR": "1", "ANSIBLE_RETRY_FILES_ENABLED": "False"},
            )
            if rc.returncode:
                status = "failed"
                code = "ssh_unreachable" if rc.returncode == 4 else "ansible_failed"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        status, code = "failed", "ansible_unavailable"
    with connect() as db:
        db.execute("UPDATE workers SET provision_state=%s WHERE id=%s", [status, worker_id])
        event(db, "provision", status, worker=worker_id, code=code)
