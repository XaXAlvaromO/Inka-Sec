from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

Role = Literal["worker", "manager", "admin"]
# "superadmin" nunca se agrega a Role: así ni admin.py (UserCreate) ni superadmin.py (UserUpdate,
# que también reutiliza Role) pueden crear o ascender a nadie a ese rol desde la API. La única
# cuenta de superadministrador se crea con app/bootstrap_admin.py (BOOTSTRAP_SUPERADMIN_*).
ROLE_LABELS = {"worker": "Trabajador", "manager": "Gestor", "admin": "Administrador", "superadmin": "Superadministrador"}
EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
# Pedido de Vero: a los roles admin, gestor y trabajador solo se les crea la cuenta con un
# correo de uno de estos proveedores (así la contraseña inicial llega siempre a un correo
# real que la persona puede revisar, nunca a un dominio corporativo que nadie monitorea).
ALLOWED_EMAIL_DOMAINS = {"gmail.com", "hotmail.com", "outlook.com"}


def validate_allowed_email_domain(email: str) -> str:
    domain = email.rsplit("@", 1)[-1].lower()
    if domain not in ALLOWED_EMAIL_DOMAINS:
        raise ValueError("El correo debe ser de gmail.com, hotmail.com o outlook.com")
    return email

class UserCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=180, pattern=EMAIL_PATTERN)
    area: str = Field(min_length=2, max_length=100)
    role: Role = "worker"

    @field_validator("email")
    @classmethod
    def _email_domain(cls, value: str) -> str:
        return validate_allowed_email_domain(value)

class UserUpdate(BaseModel):
    role: Role | None = None
    is_active: bool | None = None

def user_row(u) -> dict:
    """Representación de un usuario en las tablas del panel de administración."""
    return {"id":u.id,"name":u.name,"email":u.email,"area":u.area.name if u.area else "Sin área","role":ROLE_LABELS.get(u.role,u.role),"status":"Activo" if u.is_active else "Inactivo","twoFactor":u.role in {"manager","admin","superadmin"}}
