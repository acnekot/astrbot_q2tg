#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import getpass


def _build_client_kwargs(proxy_type: str, proxy_host: str, proxy_port: int):
    proxy_type = proxy_type.strip().lower()
    if proxy_type == "mtproxy":
        proxy_type = "mtproto"
    if not proxy_type:
        return {}

    if proxy_type in {"socks5", "socks4", "http"}:
        from python_socks import ProxyType

        proxy_type_map = {
            "socks5": ProxyType.SOCKS5,
            "socks4": ProxyType.SOCKS4,
            "http": ProxyType.HTTP,
        }
        username = input("proxy username (optional): ").strip() or None
        password = getpass.getpass("proxy password (optional): ").strip() or None
        return {
            "proxy": (
                proxy_type_map[proxy_type],
                proxy_host,
                proxy_port,
                True,
                username,
                password,
            )
        }

    if proxy_type == "mtproto":
        from telethon.network import connection

        secret = getpass.getpass("mtproto secret: ").strip()
        mtproto_connection = getattr(
            connection, "ConnectionTcpMTProxyRandomizedIntermediate", None
        ) or getattr(connection, "ConnectionTcpMTProxyIntermediate", None)
        if mtproto_connection is None:
            raise RuntimeError("当前 Telethon 版本不支持 MTProto 代理连接。")
        return {
            "connection": mtproto_connection,
            "proxy": (proxy_host, proxy_port, secret),
        }

    raise ValueError("unsupported proxy type")


async def main() -> None:
    from telethon import TelegramClient
    from telethon.errors import SessionPasswordNeededError
    from telethon.sessions import StringSession

    api_id = int(input("api_id: ").strip())
    api_hash = getpass.getpass("api_hash: ").strip()
    phone = input("phone (+8613...): ").strip()

    proxy_type = input("proxy type [blank/socks5/socks4/http/mtproto]: ").strip().lower()
    proxy_host = ""
    proxy_port = 0
    if proxy_type:
        proxy_host = input("proxy host: ").strip()
        proxy_port = int(input("proxy port: ").strip())

    client = TelegramClient(
        StringSession(),
        api_id,
        api_hash,
        **_build_client_kwargs(proxy_type, proxy_host, proxy_port),
    )

    await client.connect()
    try:
        await client.send_code_request(phone)
        code = input("login code: ").strip()
        try:
            await client.sign_in(phone=phone, code=code)
        except SessionPasswordNeededError:
            password = getpass.getpass("2FA password: ").strip()
            await client.sign_in(password=password)

        print("\nStringSession:\n")
        print(client.session.save())
        print("\n把上面的值填到 mtproto_session_string 即可。")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
