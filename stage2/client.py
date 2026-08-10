import json
import socket
import threading


from protocol import(
    StatusCode,
    encode_packet,
    encode_udp_packet,
)


from tcp_transport import(
    recv_tcrp_message,
)


SERVER_ADDRESS = ("127.0.0.1", 9001)  # 一旦ローカル通信を想定

DISCONNECT_MESSAGE = "__DISCONNECTED__"


def select_operation() -> tuple[int, str, str, str]:
    """operation, room_name, user_name, passwordを返す"""
    while True:
        try:
            operation = int(input(
                "以下の内容から選び番号を入力してください。\n"
                "1. ルームを作成\n"
                "2. ルームに参加\n"
                "> "
            ))

            if operation in {1, 2}:   
                break

        except ValueError:
            print("入力値が間違っています。")
            continue

    if operation == 1:
        while True:
            room_name = input(
                "作成するルーム名を入力してください。\n"
                "> "
                ).strip()

            if room_name:
                break
    else:
        while True:
            room_name = input(
                "参加するルーム名を入力してください。\n"
                "> "
                ).strip()

            if room_name:
                break

    while True:
        user_name = input(
            "ユーザー名を入力してください。\n"
            "> "
            ).strip()

        if user_name:
            break

    if operation == 1:
        password = input(
            "パスワードを作成する場合は、パスワードを入力してください。\n"
            "不要な場合は、そのままEnterを押してください。\n"
            "> "
        ).strip()
    else:
        password = input(
            "ルームのパスワードを入力してください。パスワードが不要なルームはそのままEnterを押してください。\n"
            "> "
        ).strip()

    return operation, room_name, user_name, password


def request_room(
        operation: int,
        room_name: str,
        user_name: str,
        password: str
) -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client_socket:
            client_socket.connect(SERVER_ADDRESS)

            operation_payload = {
                "user_name" : user_name,
                "password" : password if password else None
            }

            operation_payload_json = json.dumps(operation_payload)

            request_packet = encode_packet(
                operation=operation,
                state=0,
                room_name=room_name,
                operation_payload_bytes=operation_payload_json.encode("utf-8")
            )

            client_socket.sendall(request_packet)

            header, room_name_bytes, payload_bytes = recv_tcrp_message(client_socket)   # サーバーからの応答

            response_room_name = room_name_bytes.decode("utf-8")

            if header.operation != operation or header.state != 1 or response_room_name != room_name:      # レスポンス内容の検証
                raise ValueError("不正なレスポンスです")

            if len(payload_bytes) != 1:
                raise ValueError("不正なステータスコードです。")

            status_code = StatusCode(int.from_bytes(payload_bytes,"big"))

            if status_code == StatusCode.SUCCESS:
                header, room_name_bytes, token_bytes = recv_tcrp_message(client_socket)     # サーバーからの応答
                response_room_name = room_name_bytes.decode("utf-8")
                token = token_bytes.decode("utf-8")

                if header.operation != operation or header.state != 2 or room_name != response_room_name:      # レスポンスヘッダーの検証
                    raise ValueError("不正なレスポンスです")

                if operation == 1:
                    print(f"{room_name}を作成しました。")
                elif operation == 2:
                    print(f"{room_name}に参加しました。")

                return token

            elif status_code == StatusCode.ROOM_ALREADY_EXISTS:
                print("ルームが既に存在します。")

            elif status_code == StatusCode.INVALID_PASSWORD:
                print("パスワードが異なります。")

            elif status_code == StatusCode.ROOM_NOT_FOUND:
                print("ルームが見つかりません。")

            elif status_code == StatusCode.INVALID_REQUEST:
                print("不正なリクエストです。")

        

    except ConnectionError as error:
        print(f"サーバーとの接続が切れました。: {error}")

    except KeyboardInterrupt:
        print("\nチャットを終了します。")

    except ValueError as error:
        print(f"サーバーから不正なレスポンスを受信しました。: {error}")


def receive_udp_dgram(
        udp_socket: socket.socket,
        disconnected_event: threading.Event
) -> None:
    
    while True:
        try:
            message_bytes, _ = udp_socket.recvfrom(4094)

            message = message_bytes.decode("utf-8")

            if message == DISCONNECT_MESSAGE:
                print("タイムアウトによりルームから切断されました。")

                disconnected_event.set()
                break

            print(f"{message}\n")

        except UnicodeDecodeError as error:
            print(f"不正なメッセージを受信しました: {error}")

        except OSError:
            break


def run_udp_chat(
        room_name: str,
        user_name: str,
        token: str
) -> None:

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp_client_socket:
            register_dgram = encode_udp_packet(
                room_name=room_name,
                token=token,
                message=""
            )

            udp_client_socket.sendto(register_dgram, SERVER_ADDRESS)  # 空のメッセージを送信

            disconnected_event = threading.Event()

            # メッセージ受信スレッド
            receive_thread = threading.Thread(
                target=receive_udp_dgram,
                args=(udp_client_socket, disconnected_event),
                daemon=True     # デーモンスレッドしか動いていない場合終了する
            )

            receive_thread.start()
            
            while True:
                while True:
                    message = input("\n")

                    if disconnected_event.is_set():
                        break

                    if message.strip() == "":
                        print("メッセージを入力してください。\n")
                        continue

                    break

                if disconnected_event.is_set():
                    break

                relay_message = f"{user_name} : {message}"
                if len(relay_message.encode("utf-8")) > 4094:
                    print("メッセージのサイズが上限を超えました。")
                    continue
                
                udp_dgram = encode_udp_packet(
                    room_name=room_name,
                    token=token,
                    message=message
                )

                udp_client_socket.sendto(udp_dgram, SERVER_ADDRESS)

    except KeyboardInterrupt:
        print("ルームから退出しました")


def main() -> None:
    try:
        while True:
            operation, room_name, user_name, password = select_operation()

            token = request_room(
                operation=operation,
                room_name=room_name,
                user_name=user_name,
                password=password
            )  

            if token is None:
                continue

            run_udp_chat(
                room_name=room_name,
                user_name=user_name,
                token=token
            )
            
    except KeyboardInterrupt:
        print("チャットを終了します。")


if __name__ == "__main__":
    main()
