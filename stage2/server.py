import json
import socket
import threading
import time


from tcp_transport import(
    recv_tcrp_message
)


from protocol import(
    StatusCode,
    encode_packet,
    decode_udp_packet
)


from room_manager import (
    RoomManager,
    RoomAlreadyExistsError,
    RoomNotFoundError,
    InvalidRoomPasswordError
)


SERVER_ADDRESS = "0.0.0.0"  # 全てのネットワークインターフェースから受け付ける
SERVER_PORT = 9001

DISCONNECT_MESSAGE = "__DISCONNECTED__"


def run_tcp_server(
        rooms: RoomManager,
        stop_event: threading.Event
) -> None:
    
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:
        server_socket.bind((SERVER_ADDRESS, SERVER_PORT))
        print("TCPスレッドを起動します。")

        server_socket.listen(1)

        server_socket.settimeout(1.0)

        while not stop_event.is_set():
            try:
                connection, client_address = server_socket.accept()
            except socket.timeout:
                continue

            try:
                with connection:
                    header, room_name_bytes, operation_payload_bytes = recv_tcrp_message(connection=connection)

                    if header.operation not in {1, 2} or header.state != 0:  # リクエストのヘッダー検証
                        print("不正なリクエストです。リクエストを破棄します。")
                        continue

                    room_name = room_name_bytes.decode("utf-8")

                    # リクエストボディを解析・検証
                    try:
                        operation_payload = json.loads(operation_payload_bytes.decode("utf-8"))  # jsonをPythonの辞書に変換

                        user_name = operation_payload["user_name"]
                        password = operation_payload["password"]

                        if not isinstance(user_name, str) or not user_name.strip():
                            raise ValueError("不正なユーザー名です。")

                        if password is not None and not isinstance(password, str):
                            raise ValueError("passwordが不正です。")

                        status_code = StatusCode.SUCCESS
                        
                    except (
                        json.JSONDecodeError,  # 不正なJSON
                        KeyError,  # 必要なキーがない場合
                        TypeError,  # jsonを解析後、辞書でなかった場合など
                        ValueError
                    ):
                        status_code = StatusCode.INVALID_REQUEST
                    
                    if status_code == StatusCode.SUCCESS and header.operation == 1:
                        # ルーム作成
                        try:
                            token = rooms.create_room(
                                room_name=room_name,
                                user_name=user_name,
                                ip_address=client_address[0],  # ポート番号はUDPで通信するときに変わってしまうため不要
                                password=password
                            )

                            print(f"{user_name}が{room_name}を作成しました。")

                        except RoomAlreadyExistsError:
                            status_code = StatusCode.ROOM_ALREADY_EXISTS

                        except ValueError:
                            status_code = StatusCode.INVALID_REQUEST

                    elif status_code == StatusCode.SUCCESS and header.operation == 2:
                        # ルーム参加
                        try:
                            token = rooms.join_room(
                                room_name=room_name,
                                user_name=user_name,
                                ip_address=client_address[0],
                                password=password
                            )

                            print(f"{user_name}が{room_name}に参加しました。")

                        except RoomNotFoundError:
                            status_code = StatusCode.ROOM_NOT_FOUND

                        except InvalidRoomPasswordError:
                            status_code = StatusCode.INVALID_PASSWORD

                        except ValueError:
                            status_code = StatusCode.INVALID_REQUEST

                    response_packet = encode_packet(
                        operation=header.operation,
                        state=1,
                        room_name=room_name,
                        operation_payload_bytes=status_code.to_bytes(
                            length=1,
                            byteorder="big"
                        )
                    )

                    connection.sendall(response_packet)     # ステータスコードの送信

                    # トークンの送信
                    if status_code == StatusCode.SUCCESS:
                        final_packet = encode_packet(
                            operation=header.operation,
                            state=2,
                            room_name=room_name,
                            operation_payload_bytes=token.encode("utf-8")
                        )

                        connection.sendall(final_packet)        

            except ConnectionError as error:
                print(f"クライアントとの接続が切断されました。: {error}")

            except UnicodeDecodeError as error:
                print(f"文字列のデコードに失敗しました。: {error}")

            except ValueError as error:
                print(f"不正なTCRPメッセージを受信しました。: {error}")

            except OSError as error:
                print(f"ソケット通信でエラーが発生しました。: {error}")


def run_udp_server(
        rooms: RoomManager,
        stop_event: threading.Event
) -> None:
    
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp_server_socket:
        # ソケットの設定値を変更
        udp_server_socket.setsockopt(
            socket.SOL_SOCKET,      # ソケットそのもに関する設定
            socket.SO_RCVBUF,       # ソケットの受信バッファサイズ
            4 * 1024 * 1024,
        )

        udp_server_socket.bind((SERVER_ADDRESS, SERVER_PORT))
        print("UDPスレッドを起動します。")

        udp_server_socket.settimeout(1.0)
        last_timeout_check = time.monotonic()

        while not stop_event.is_set():
            try:
                data_bytes, client_address = udp_server_socket.recvfrom(4096)

                room_name, token, message = decode_udp_packet(data_bytes)

                try:
                    if message == "":
                        # 各ルーム内のユーザーのUDPアドレスを登録するために、仕様として空メッセージを受け取る
                        rooms.register_udp_address(
                            room_name=room_name,
                            token=token,
                            udp_address=client_address
                        )

                        continue

                    rooms.validate_udp_client(
                        room_name=room_name,
                        token=token,
                        udp_address=client_address
                    )

                except ValueError as error: 
                    print(f"不正なクライアントです。: {error}")
                    continue

                # 最終送信時刻を更新
                rooms.update_last_seen(
                    room_name=room_name,
                    token=token
                )

                relay_addresses = rooms.get_relay_addresses(
                        room_name=room_name,
                        sender_token=token
                )

                sender_name = rooms.get_user_name(
                    room_name=room_name,
                    token=token
                )

                relay_message = f"{sender_name} : {message}"
                message_bytes = relay_message.encode("utf-8")

                if len(message_bytes) > 4094:
                    print("メッセージのサイズが上限を超えています。")
                    continue

                for udp_address in relay_addresses:
                    udp_server_socket.sendto(message_bytes, udp_address)

            except ValueError as error:
                print(f"不正なUDPデータグラムを受信しました: {error}")

            except socket.timeout:
                pass

            # continueでループの最初に戻る前に以下の処理が実行される
            finally:
                current_time = time.monotonic()

                # ループのたびにタイムアウト処理をすると計算量が多くなるため1秒に設定する
                if current_time - last_timeout_check >= 1.0:
                    timeout_addresses =  rooms.remove_timeout_clients()

                    message = DISCONNECT_MESSAGE.encode("utf-8")
                    for udp_address in timeout_addresses:
                        udp_server_socket.sendto(message, udp_address)

                    last_timeout_check = current_time


def main() -> None:
    
    rooms = RoomManager()

    stop_event = threading.Event()

    tcp_thread = threading.Thread(
        target=run_tcp_server,
        args=(rooms,stop_event)
    )

    udp_thread = threading.Thread(
        target=run_udp_server,
        args=(rooms,stop_event)
    )

    tcp_thread.start()
    udp_thread.start()

    try:
        while tcp_thread.is_alive() or udp_thread.is_alive():
            tcp_thread.join(timeout=0.5)  # メインスレッドにtcpとudpのスレッドが終了するまで待機してもらう
            udp_thread.join(timeout=0.5)

    except KeyboardInterrupt:
        print("\nサーバーを停止します。")
        stop_event.set()

        tcp_thread.join()
        udp_thread.join()


if __name__ == "__main__":
    main()