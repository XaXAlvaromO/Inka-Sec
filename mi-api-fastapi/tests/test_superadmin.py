"""Superadministrador: alta de empresas con su primer administrador, vista de todas las
empresas, gestión de cualquier usuario y protección de la propia cuenta de superadministrador.
"""
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.main import app
from app.models.challenge import Challenge, ChallengeAttempt
from app.models.models import Area, AuditLog, Company, LearningModule, ModuleProgress, User
from conftest import API, WELCOME_OUTBOX, csrf, login


def test_superadmin_requires_2fa_to_login(world, client_for):
    client = client_for()
    r = login(client, world.super)
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "superadmin"


def test_superadmin_lists_only_client_companies_not_the_platform_company(world, client_for):
    sup = client_for(world.super)
    r = sup.get(f"{API}/superadmin/companies")
    assert r.status_code == 200
    names = {c["name"] for c in r.json()}
    assert {"A", "B"} <= names
    assert world.platform.name not in names


def test_superadmin_company_listing_counts_users_and_admins(world, client_for):
    sup = client_for(world.super)
    rows = {c["id"]: c for c in sup.get(f"{API}/superadmin/companies").json()}
    row = rows[world.co.id]
    # world.co tiene w1, w2 (worker), mgr (manager) y adm (admin): 4 usuarios, 1 administrador.
    assert row["users"] == 4 and row["admins"] == 1


def test_superadmin_creates_company_with_admin_and_sends_welcome_email(world, client_for, db):
    sup = client_for(world.super)
    payload = {"company_name": "Nueva Empresa SAC", "admin_name": "Rosa Admin", "admin_email": "rosa@gmail.com"}
    r = sup.post(f"{API}/superadmin/companies", json=payload, headers=csrf(sup))
    assert r.status_code == 201
    body = r.json()
    # La contraseña temporal ya no viaja en la respuesta: solo llega por correo.
    assert body["role"] == "Administrador" and body["email_sent"] is True and "temporary_password" not in body
    assert body["company"]["name"] == "Nueva Empresa SAC"

    db.expire_all()
    company = db.scalar(select(Company).where(Company.name == "Nueva Empresa SAC"))
    assert company is not None and company.slug == "nueva-empresa-sac"
    admin = db.scalar(select(User).where(User.email == "rosa@gmail.com"))
    assert admin.role == "admin" and admin.company_id == company.id and admin.area_id is None

    sent = WELCOME_OUTBOX[-1]
    assert sent["to"] == "rosa@gmail.com" and sent["role_label"] == "Administrador" and sent["temporary_password"]

    # El administrador recién creado inicia sesión con la contraseña temporal (no con la
    # PASSWORD genérica de la fixture) y solo ve su propia empresa, vacía de todo lo demás.
    new_admin_client = TestClient(app)
    assert login(new_admin_client, admin, password=sent["temporary_password"]).status_code == 200
    assert new_admin_client.get(f"{API}/admin/users").json() == [
        {"id": admin.id, "name": "Rosa Admin", "email": "rosa@gmail.com", "area": "Sin área", "role": "Administrador", "status": "Activo", "twoFactor": True}
    ]


def test_superadmin_cannot_create_company_with_duplicate_name(world, client_for):
    sup = client_for(world.super)
    first = {"company_name": "Constructora Lima", "admin_name": "Primer Admin", "admin_email": "primero@gmail.com"}
    assert sup.post(f"{API}/superadmin/companies", json=first, headers=csrf(sup)).status_code == 201
    # Sin distinguir mayúsculas/minúsculas: "constructora lima" también cuenta como duplicado.
    second = {"company_name": "constructora lima", "admin_name": "Otro Admin", "admin_email": "otro@gmail.com"}
    assert sup.post(f"{API}/superadmin/companies", json=second, headers=csrf(sup)).status_code == 409


def test_superadmin_cannot_create_admin_with_duplicate_email(world, client_for):
    sup = client_for(world.super)
    first = {"company_name": "Empresa Original", "admin_name": "Primero", "admin_email": "duplicado@gmail.com"}
    assert sup.post(f"{API}/superadmin/companies", json=first, headers=csrf(sup)).status_code == 201
    payload = {"company_name": "Empresa C", "admin_name": "Duplicado", "admin_email": "duplicado@gmail.com"}
    assert sup.post(f"{API}/superadmin/companies", json=payload, headers=csrf(sup)).status_code == 409


def test_superadmin_rejects_disallowed_admin_email_domain(world, client_for):
    sup = client_for(world.super)
    payload = {"company_name": "Empresa D", "admin_name": "Admin D", "admin_email": "admin@empresa.pe"}
    assert sup.post(f"{API}/superadmin/companies", json=payload, headers=csrf(sup)).status_code == 422


def test_superadmin_company_creation_rolls_back_if_welcome_email_fails(world, client_for, db, monkeypatch):
    from app.services import superadmin_service
    from app.services.email_service import EmailDeliveryError

    def boom(to, **kw): raise EmailDeliveryError("Fallo SMTP")
    monkeypatch.setattr(superadmin_service, "send_welcome_email", boom)
    sup = client_for(world.super)
    payload = {"company_name": "Empresa Fallida", "admin_name": "Admin Fallido", "admin_email": "fallido@gmail.com"}
    r = sup.post(f"{API}/superadmin/companies", json=payload, headers=csrf(sup))
    assert r.status_code == 503
    db.expire_all()
    assert db.scalar(select(Company).where(Company.name == "Empresa Fallida")) is None
    assert db.scalar(select(User).where(User.email == "fallido@gmail.com")) is None


def test_superadmin_lists_users_of_any_company(world, client_for):
    sup = client_for(world.super)
    emails_a = {u["email"] for u in sup.get(f"{API}/superadmin/companies/{world.co.id}/users").json()}
    emails_b = {u["email"] for u in sup.get(f"{API}/superadmin/companies/{world.other.id}/users").json()}
    assert world.adm.email in emails_a and world.mgr.email in emails_a
    assert world.outsider.email in emails_b and world.outsider.email not in emails_a


def test_superadmin_company_users_404_for_unknown_or_platform_company(world, client_for):
    sup = client_for(world.super)
    assert sup.get(f"{API}/superadmin/companies/999999/users").status_code == 404
    # La empresa interna de la plataforma no se gestiona como una empresa cliente.
    assert sup.get(f"{API}/superadmin/companies/{world.platform.id}/users").status_code == 404


def test_superadmin_can_deactivate_and_delete_users_of_any_company(world, client_for, db):
    sup = client_for(world.super)
    url = f"{API}/superadmin/users/{world.outsider.id}"
    assert sup.patch(url, json={"is_active": False}, headers=csrf(sup)).status_code == 200
    db.expire_all()
    assert db.get(User, world.outsider.id).is_active is False

    assert sup.delete(f"{API}/superadmin/users/{world.w1.id}", headers=csrf(sup)).status_code == 200
    # select() en vez de db.get(): el objeto ya vivía en la sesión de la prueba (lo creó la
    # fixture world) y otra sesión lo borró; get() intentaría refrescarlo y lanzaría
    # ObjectDeletedError en vez de devolver None.
    assert db.scalar(select(User).where(User.id == world.w1.id)) is None


def test_superadmin_deleting_the_sole_admin_also_deletes_the_whole_company(world, client_for, db):
    # IDs capturados antes de borrar nada: tras la cascada, world.w1/world.adm/world.co
    # quedan sin fila en la base y acceder a sus atributos relanzaría ObjectDeletedError.
    company_id, admin_id, w1_id, outsider_id, other_id = world.co.id, world.adm.id, world.w1.id, world.outsider.id, world.other.id

    # Datos reales de la empresa A antes de borrar: progreso de un trabajador, un intento de
    # reto y un registro de auditoría cuyo actor es el propio administrador que se va a borrar
    # (para comprobar que nada de esto queda huérfano, sino limpio o sin esa referencia).
    worker = client_for(world.w1)
    assert worker.post(f"{API}/worker/modules/{world.mods[0].id}/complete", headers=csrf(worker)).status_code == 200
    assert worker.post(f"{API}/worker/challenges/{world.c1.id}/answer", json={"choice": 1}, headers=csrf(worker)).status_code == 200
    adm = client_for(world.adm)
    assert adm.post(f"{API}/admin/users", json={"name": "Temporal", "email": "temporal@gmail.com", "area": "Finanzas"}, headers=csrf(adm)).status_code == 200
    db.expire_all()
    assert db.scalar(select(func.count(ModuleProgress.id)).where(ModuleProgress.user_id == w1_id)) == 1
    assert db.scalar(select(func.count(ChallengeAttempt.id)).where(ChallengeAttempt.user_id == w1_id)) == 1
    created_log = db.scalar(select(AuditLog).where(AuditLog.action == "USER_CREATED"))
    assert created_log.company_id == company_id and created_log.user_id == admin_id

    sup = client_for(world.super)
    r = sup.delete(f"{API}/superadmin/users/{admin_id}", headers=csrf(sup))
    assert r.status_code == 200
    assert r.json() == {"ok": True, "company_deleted": True}

    db.expire_all()
    assert db.scalar(select(Company).where(Company.id == company_id)) is None
    assert db.scalar(select(func.count(User.id)).where(User.company_id == company_id)) == 0
    assert db.scalar(select(func.count(Area.id)).where(Area.company_id == company_id)) == 0
    assert db.scalar(select(func.count(LearningModule.id)).where(LearningModule.company_id == company_id)) == 0
    assert db.scalar(select(func.count(Challenge.id)).where(Challenge.company_id == company_id)) == 0
    assert db.scalar(select(func.count(ModuleProgress.id)).where(ModuleProgress.user_id == w1_id)) == 0
    assert db.scalar(select(func.count(ChallengeAttempt.id)).where(ChallengeAttempt.user_id == w1_id)) == 0
    # La empresa B (ajena) no se toca.
    assert db.scalar(select(Company).where(Company.id == other_id)) is not None
    assert db.scalar(select(User).where(User.id == outsider_id)) is not None
    # Los registros de auditoría no se borran: quedan como historial, pero ninguno apunta ya
    # a la empresa borrada ni al administrador borrado (igual que ON DELETE SET NULL).
    db.refresh(created_log)
    assert created_log.company_id is None and created_log.user_id is None
    deleted_log = db.scalar(select(AuditLog).where(AuditLog.action == "COMPANY_DELETED"))
    assert deleted_log is not None and deleted_log.company_id != company_id
    assert deleted_log.details["company_name"] == "A" and deleted_log.details["reason"] == "last_admin_deleted"


def test_superadmin_deleting_one_of_several_admins_keeps_the_company(world, client_for, db):
    company_id, admin_id, mgr_id = world.co.id, world.adm.id, world.mgr.id

    # Si la empresa tiene otro administrador, borrar a uno no debe dejarla sin gestión.
    adm = client_for(world.adm)
    r = adm.patch(f"{API}/admin/users/{world.mgr.id}", json={"role": "admin"}, headers=csrf(adm))
    assert r.status_code == 200

    sup = client_for(world.super)
    r = sup.delete(f"{API}/superadmin/users/{admin_id}", headers=csrf(sup))
    assert r.status_code == 200
    assert r.json() == {"ok": True, "company_deleted": False}

    db.expire_all()
    assert db.scalar(select(Company).where(Company.id == company_id)) is not None
    assert db.scalar(select(User).where(User.id == admin_id)) is None
    remaining_admin = db.scalar(select(User).where(User.id == mgr_id))
    assert remaining_admin is not None and remaining_admin.role == "admin"


def test_superadmin_resets_an_admins_password(world, client_for):
    """Cuando un administrador olvida su contraseña, el superadministrador le genera una
    nueva: solo llega por correo, y la cuenta vuelve a pedir el cambio en el primer ingreso."""
    from conftest import RESET_OUTBOX, login
    sup = client_for(world.super)
    r = sup.post(f"{API}/superadmin/users/{world.adm.id}/reset-password", headers=csrf(sup))
    assert r.status_code == 200 and r.json() == {"ok": True, "email_sent": True}
    sent = RESET_OUTBOX[-1]
    assert sent["to"] == world.adm.email and sent["temporary_password"]
    login_r = login(client_for(), world.adm, sent["temporary_password"])
    assert login_r.status_code == 200
    assert login_r.json()["user"]["must_change_password"] is True


def test_superadmin_cannot_reset_a_manager_or_workers_password(world, client_for):
    # Esos los resuelve el administrador de la empresa (app/api/routes/admin.py), no el superadmin.
    sup = client_for(world.super)
    assert sup.post(f"{API}/superadmin/users/{world.mgr.id}/reset-password", headers=csrf(sup)).status_code == 400
    assert sup.post(f"{API}/superadmin/users/{world.w1.id}/reset-password", headers=csrf(sup)).status_code == 400


def test_superadmin_account_can_never_be_demoted_deactivated_or_deleted(world, client_for, db):
    sup = client_for(world.super)
    url = f"{API}/superadmin/users/{world.super.id}"
    assert sup.patch(url, json={"is_active": False}, headers=csrf(sup)).status_code == 403
    assert sup.patch(url, json={"role": "admin"}, headers=csrf(sup)).status_code == 403
    assert sup.delete(url, headers=csrf(sup)).status_code == 403
    db.expire_all()
    me = db.get(User, world.super.id)
    assert me.role == "superadmin" and me.is_active is True
