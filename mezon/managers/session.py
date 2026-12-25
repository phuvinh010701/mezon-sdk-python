from mezon.api.mezon_api import MezonApi
from mezon.models import (
    ApiAccountApp,
    ApiAuthenticateRequest,
)
from mezon.session import Session


class SessionManager:
    def __init__(self, api_client: MezonApi, session: Session | None = None):
        self.api_client = api_client
        self.session = session

    def get_session(self) -> Session:
        return self.session

    async def authenticate(self, client_id: str | int, client_secret: str) -> Session:
        # Same credentials as the TypeScript SDK: the API key is the username.
        return await self.api_client.mezon_authenticate(
            basic_auth_username=client_secret,
            basic_auth_password="",
            body=ApiAuthenticateRequest(
                account=ApiAccountApp(appid=str(client_id), token=client_secret)
            ),
        )
