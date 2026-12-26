from __future__ import annotations

from pydantic import (
    BaseModel,
    Field,
    HttpUrl,
    SecretStr,
    model_validator,
)


class Config(BaseModel):
    ncqrcode_base_url: HttpUrl | None = None
    ncqrcode_token: SecretStr | None = None
    ncqrcode_max_qr_notifications: int = Field(default=5, ge=1)

    @model_validator(mode="after")
    def require_complete_connection(self) -> Config:
        if (self.ncqrcode_base_url is None) != (self.ncqrcode_token is None):
            raise ValueError("NapCat 连接配置必须同时填写地址和密钥")
        return self

    @property
    def configured(self) -> bool:
        return self.ncqrcode_base_url is not None
