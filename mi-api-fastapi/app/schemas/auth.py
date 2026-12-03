import re

from pydantic import BaseModel, Field, field_validator

class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    # Tope de longitud: Argon2 sobre contraseñas gigantes sería un vector de DoS.
    password: str = Field(min_length=1, max_length=256)

class Verify2FAIn(BaseModel):
    challenge_id: str = Field(min_length=32, max_length=64, pattern=r"^[0-9a-f]+$")
    code: str = Field(pattern=r"^\d{6}$")

# Pedido de Vero: que la contraseña nueva exija, además del mínimo de caracteres, al menos
# un número y un carácter especial (no solo letras).
_HAS_DIGIT = re.compile(r"\d")
_HAS_SPECIAL = re.compile(r"[^A-Za-z0-9]")

class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    # Mismo mínimo que ya pedía el formulario de inicio de sesión del frontend (minLength=8).
    new_password: str = Field(min_length=8, max_length=256)

    @field_validator("new_password")
    @classmethod
    def _new_password_strength(cls, value: str) -> str:
        if not _HAS_DIGIT.search(value):
            raise ValueError("La contraseña nueva debe incluir al menos un número.")
        if not _HAS_SPECIAL.search(value):
            raise ValueError("La contraseña nueva debe incluir al menos un carácter especial.")
        return value
