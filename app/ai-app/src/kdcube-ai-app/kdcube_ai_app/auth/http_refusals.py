# SPDX-License-Identifier: MIT
"""HTTP response contract for requests with no recognized sign-in."""

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

SIGN_IN_REQUIRED = "sign_in_required"


class SignInRequired(HTTPException):
    def __init__(
        self, status_code: int = 401, detail: str = "User is required.", headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)

    def body(self) -> dict[str, str]:
        return {"detail": self.detail, "code": SIGN_IN_REQUIRED}


def refusal_for_caller(caller, status_code: int, detail: str) -> HTTPException:
    user_type = getattr(caller, "user_type", None)
    if caller is None or str(getattr(user_type, "value", user_type)).lower() == "anonymous":
        return SignInRequired(status_code, detail)
    return HTTPException(status_code=status_code, detail=detail)


async def sign_in_required_handler(_request: Request, exc: SignInRequired) -> JSONResponse:
    return JSONResponse(exc.body(), status_code=exc.status_code, headers=exc.headers)
