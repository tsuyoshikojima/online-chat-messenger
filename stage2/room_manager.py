import secrets  # 機密を扱うために安全な乱数を生成
import threading
import time
from typing import Any


CLIENT_TIMEOUT = 30.0


# ステータスコードに対応した独自例外を定義
class RoomAlreadyExistsError(Exception):
    """作成したいルーム名が既に存在するときに投げる例外"""
    pass


class RoomNotFoundError(Exception):
    """参加したいルームが存在しない場合に投げる例外"""
    pass


class InvalidRoomPasswordError(Exception):
    """パスワードが一致しない場合に投げる例外"""
    pass


class RoomManager:
    """ルームに関する情報と処理"""

    def __init__(self) -> None:
        self._rooms: dict[str, dict[str, Any]] = {}    # RoomManagerのインスタンス生成時はルームが存在しないので空の辞書とする
        self._lock = threading.Lock()  # 複数スレッドが共有データを同時に操作しないようにLockオブジェクトを作る

    def create_room(
            self, 
            room_name: str, 
            user_name: str, 
            ip_address: str,
            password: str | None = None  # strまたはNoneを受け取る。初期値はNone
    ) -> str:

        if not user_name.strip():
            raise ValueError("ユーザ名がないです。")

        host_token = secrets.token_urlsafe(32)  # ルーム作成者はhostとして扱うためhost_tokenを生成

        with self._lock:
            if room_name in self._rooms:
                raise RoomAlreadyExistsError("既に存在するルーム名です。")
            
            self._rooms[room_name] = {
                "host_token" : host_token,      # ホストトークンとパスワードはホストが作成したものであるが、ルーム固有の情報として管理する
                "password" : password,

                "members" : {
                    host_token : {      # UDPパケットのボディは room_name | token | message　のためトークンをキーとしてメンバーを管理する
                        "user_name" : user_name,
                        "ip_address" : ip_address,
                        "udp_address" : None,
                        "last_seen" : None       
                    }                               
                }                                   
            }

        return host_token  # クライアントにtokenを渡す必要があるため

    def join_room(
            self,
            room_name: str,
            user_name: str,
            ip_address: str,
            password: str | None
    ) -> str:
        
        if not user_name.strip():
            raise ValueError("ユーザー名がないです。")

        with self._lock:
            if room_name not in self._rooms:
                raise RoomNotFoundError("ルームが見つかりません。")

            room = self._rooms[room_name]

            # パスワードの確認
            if room["password"] is not None and room["password"] != password:
                raise InvalidRoomPasswordError("パスワードが一致しません。")

            user_token = secrets.token_urlsafe(32)

            room["members"][user_token] = {
                "user_name" : user_name,
                "ip_address" : ip_address,
                "udp_address" : None,
                "last_seen" : None
            }

        return user_token

    def register_udp_address(
            self,
            room_name: str,
            token: str,
            udp_address: tuple[str, int]
    ) -> None:
        """トークンとIPアドレスを検証し、ユーザーのUDPアドレスを登録する。また登録時間も記録する。"""

        with self._lock:
            if room_name not in self._rooms:
                raise ValueError("不正なルーム名です。")

            members = self._rooms[room_name]["members"]

            if token not in members:
                raise ValueError("不正なトークンです。")

            member = members[token]

            if member["ip_address"] != udp_address[0]:
                raise ValueError("不正なIPアドレスです。")

            if member["udp_address"] is None:
                member["udp_address"] = udp_address

            member["last_seen"] = time.monotonic()  # 登録時間を記録

    def validate_udp_client(
            self,
            room_name: str,
            token: str,
            udp_address: tuple[str, int]
    ) -> None:
        """リレー配信を行う前に正しいクライアントか検証する"""

        with self._lock:
            if room_name not in self._rooms:
                raise ValueError("不正なルーム名です。")

            members = self._rooms[room_name]["members"]

            if token not in members:
                raise ValueError("不正なトークンです。")

            member = members[token]

            if member["ip_address"] != udp_address[0]:
                raise ValueError("不正なIPアドレスです。")

            if member["udp_address"] != udp_address:       # IPアドレスだけではポート番号が異なる別のソケットの可能性もあるのでudpアドレスも検証する
                raise ValueError("不正なUDPアドレスです。")

    def get_relay_addresses(
            self,
            room_name: str,
            sender_token: str
    ) -> list[tuple[str, int]]:
        """リレー配信先のUDPアドレスのリストを返す"""

        with self._lock:
            members = self._rooms[room_name]["members"]
            relay_addresses: list[tuple[str, int]] = []

            for token, member_info in members.items():
                if token == sender_token:
                    continue

                if member_info["udp_address"] is None:
                    continue

                relay_addresses.append(member_info["udp_address"])

        return relay_addresses

    def get_user_name(
            self,
            room_name: str,
            token: str
    ) -> str:
        """メッセージ送信者のユーザー名を取得する"""
        
        return self._rooms[room_name]["members"][token]["user_name"]

    def update_last_seen(
            self,
            room_name: str,
            token: str
    ) -> None:
        """UDPデータグラムの送信時刻を更新する"""

        with self._lock:
            self._rooms[room_name]["members"][token]["last_seen"] = time.monotonic()

    def remove_timeout_clients(self) -> list[tuple[str, int]]:
        """最終送信時刻から一定時間経過したクライアントを削除し、そのUDPアドレスを返す"""

        current_time = time.monotonic()

        timeout_udp_addresses: list[tuple[str, int]] = []
        timeout_room_names: list[str] = []

        with self._lock:
            for room_name, room in self._rooms.items():
                members = room["members"]
                host_token = room["host_token"]
                host_info = room["members"][host_token]

                if host_info["last_seen"] is not None and current_time - host_info["last_seen"] >= CLIENT_TIMEOUT:
                    # ホストがタイムアウトした場合、ルーム内のユーザー全員をタイムアウトにする
                    for user_info in members.values():
                        udp_address = user_info["udp_address"]

                        if udp_address is not None:
                            timeout_udp_addresses.append(udp_address)

                    timeout_room_names.append(room_name)

                    continue

                timeout_tokens: list[str] = []  

                for token, user_info in members.items():
                    if token == host_token:
                        continue

                    if user_info["last_seen"] is None: 
                        continue

                    if current_time - user_info["last_seen"] >= CLIENT_TIMEOUT:
                        timeout_tokens.append(token)
                        timeout_udp_addresses.append(user_info["udp_address"])

                for token in timeout_tokens:
                    print(f"{room['members'][token]['user_name']}をタイムアウトにより{room_name}から削除しました。")
                    del room["members"][token]

            for timeout_room in timeout_room_names:
                print(f"ホストのタイムアウトにより{timeout_room}を削除しました。")
                del self._rooms[timeout_room]

        return timeout_udp_addresses


                        


            
