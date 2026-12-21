"""Authentication endpoints.

* The access token is returned in the JSON body; the frontend keeps it in memory only.
* The refresh token is set as an HttpOnly cookie scoped to ``{API_V1_PREFIX}/auth`` and is
  never readable by JavaScript.
* login / refresh / logout rely on the cookie, so they require CSRF checks (``verify_csrf``).
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse

from app.api.csrf import verify_csrf
from app.api.deps import ClientDep, CurrentUser, DbSession, SettingsDep, require_permission
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, error_response
from app.modules.authentication import service
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.authentication.schemas import (
    ChangePasswordRequest,
    CurrentUserResponse,
    LoginRequest,
    TokenResponse,
)
from app.modules.authentication.sessions import IssuedTokens
from app.modules.users import service as users_service
from app.modules.users.permissions import Permissions
from app.modules.users.schemas import UserCreate, UserResponse

router = APIRouter(prefix="/auth", tags=["authentication"])

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _cookie_path(settings: Settings) -> str:
    return f"{settings.API_V1_PREFIX}/auth"


def _set_refresh_cookie(response: Response, settings: Settings, issued: IssuedTokens) -> None:
    max_age = max(0, int((issued.refresh_expires_at - datetime.now(UTC)).total_seconds()))
    response.set_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        value=issued.refresh_token,
        max_age=max_age,
        path=_cookie_path(settings),
        domain=settings.COOKIE_DOMAIN,
        secure=settings.COOKIE_SECURE,
        httponly=True,
        samesite=settings.COOKIE_SAMESITE,
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        path=_cookie_path(settings),
        domain=settings.COOKIE_DOMAIN,
        secure=settings.COOKIE_SECURE,
        httponly=True,
        samesite=settings.COOKIE_SAMESITE,
    )


async def _token_response(
    session: DbSession, settings: Settings, response: Response, issued: IssuedTokens
) -> TokenResponse:
    user = await users_service.load_principal(session, issued.user_id, issued.session_id)
    if user is None:  # deactivated between the two statements
        raise AuthenticationError(service.SESSION_EXPIRED)
    _set_refresh_cookie(response, settings, issued)
    response.headers.update(_NO_STORE)
    return TokenResponse(
        access_token=issued.access_token,
        expires_in=issued.access_expires_in,
        user=CurrentUserResponse.from_principal(user),
    )


@router.post("/login", response_model=TokenResponse, dependencies=[Depends(verify_csrf)])
async def login(
    body: LoginRequest, response: Response, session: DbSession, settings: SettingsDep, client: ClientDep
) -> TokenResponse:
    issued = await service.login(
        session, settings, email=str(body.email), password=body.password, client=client
    )
    return await _token_response(session, settings, response, issued)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    dependencies=[Depends(verify_csrf)],
    responses={401: {"description": "No valid session; the refresh cookie is cleared"}},
)
async def refresh(
    request: Request, response: Response, session: DbSession, settings: SettingsDep, client: ClientDep
) -> TokenResponse | JSONResponse:
    raw_token = request.cookies.get(settings.REFRESH_COOKIE_NAME)
    try:
        issued = await service.refresh(session, settings, raw_token=raw_token, client=client)
        return await _token_response(session, settings, response, issued)
    except AuthenticationError as exc:
        failure = error_response(exc.status_code, exc.code, exc.message, headers=_NO_STORE)
        _clear_refresh_cookie(failure, settings)
        return failure


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(verify_csrf)])
async def logout(request: Request, session: DbSession, settings: SettingsDep, client: ClientDep) -> Response:
    await service.logout(session, raw_token=request.cookies.get(settings.REFRESH_COOKIE_NAME), client=client)
    response = Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)
    _clear_refresh_cookie(response, settings)
    return response


@router.get("/me", response_model=CurrentUserResponse)
async def me(user: CurrentUser, response: Response) -> CurrentUserResponse:
    response.headers.update(_NO_STORE)
    return CurrentUserResponse.from_principal(user)


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: ChangePasswordRequest,
    user: CurrentUser,
    session: DbSession,
    settings: SettingsDep,
    client: ClientDep,
) -> Response:
    """Change your own password. Every other session of yours is signed out."""
    await service.change_password(
        session,
        settings,
        principal=user,
        current_password=body.current_password,
        new_password=body.new_password,
        client=client,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(
    body: UserCreate,
    actor: Annotated[AuthenticatedUser, Depends(require_permission(Permissions.USERS_CREATE))],
    session: DbSession,
    settings: SettingsDep,
    client: ClientDep,
) -> UserResponse:
    """Create an account. Administrators only: there is no public sign-up."""
    return await users_service.create_user(session, settings, actor=actor, data=body, client=client)
