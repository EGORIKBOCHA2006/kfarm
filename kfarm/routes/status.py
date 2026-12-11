"""Connection status shown in the operator dashboard."""

from fastapi import APIRouter, Depends, Request

from .. import broker
from ..auth import user
from ..config import ssh_networks, worker_endpoint
from ..public_kinescope import PublicKinescope


router = APIRouter()


@router.get("/api/status")
def status(request: Request, account=Depends(user)):
    source = request.app.state.kinescope
    source_kind = None
    if source and source.allows_account(account["username"]):
        source_kind = "public" if isinstance(source, PublicKinescope) else "project"
    enrollment_issues = []
    if not worker_endpoint(request.app.state.public_origin):
        enrollment_issues.append("Адрес координатора в KFARM_PUBLIC_ORIGIN должен быть доступен с удалённых ВМ.")
    try:
        if not ssh_networks():
            enrollment_issues.append("Укажите разрешённые SSH-адреса ВМ в SSH_NETWORKS.")
    except ValueError as error:
        enrollment_issues.append(str(error))
    return {
        "coordinator": True,
        "database": True,
        "broker": broker.available(),
        "kinescope": source_kind,
        "worker_enrollment": not enrollment_issues,
        "worker_enrollment_issues": enrollment_issues,
    }
