import asyncio
from unittest.mock import AsyncMock, patch


def test_wilo_capabilities_exposes_feature_gates():
    async def run():
        from open_webui.routers import chats

        settings = {
            chats.BLOCKERS_KEY: True,
            chats.TIPS_KEY: False,
            chats.QUESTIONS_KEY: True,
            chats.RULES_KEY: False,
            chats.ALERTS_KEY: True,
            chats.THREADS_KEY: {'mode': 'shadow'},
        }
        with (
            patch.object(chats.Config, 'get_many', new=AsyncMock(return_value=settings)),
            patch.object(chats, 'threads_on', new=AsyncMock(return_value=True)),
        ):
            assert await chats._wilo_capabilities('alice') == {
                'activity': True,
                'requests': True,
                'threads': True,
                'blockers': True,
                'tips': False,
                'questions': True,
                'rules': False,
                'alerts': True,
            }

    asyncio.run(run())
