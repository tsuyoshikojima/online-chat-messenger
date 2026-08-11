import json
import selectors
import socket
import threading
import time
from dataclasses import dataclass

from protocol import (
    StatusCode,
    encode_packet,
    encode_udp_packet,
)
from tcp_transport import recv_tcrp_message


SERVER_ADDRESS = ("127.0.0.1", 9001)
CLIENT_BIND_ADDRESS = "0.0.0.0"

CREATE_ROOM = 1
JOIN_ROOM = 2

REQUEST_STATE = 0
RESPONSE_STATE = 1
COMPLETE_STATE = 2

# =========================
# Load Test Settings
# =========================

# 最初は10程度で確認する。
# 最終テストでは500に変更する。
ROOM_COUNT = 495

USERS_PER_ROOM = 10

# 仕様:
# 1ユーザーが1秒に平均2メッセージ
MESSAGES_PER_CLIENT_PER_SECOND = 2

TEST_DURATION_SECONDS = 30

# UDPアドレス登録完了を少し待つ
REGISTRATION_WAIT_SECONDS = 1.0

# 最後のパケットが届くまで少し待つ
RECEIVE_GRACE_SECONDS = 2.0

MAX_UDP_RECEIVE_SIZE = 4094

DISCONNECT_MESSAGE = b"**DISCONNECTED**"
LOAD_TEST_MESSAGE = "load-test"


@dataclass
class LoadTestClient:
    user_name: str
    room_name: str
    token: str
    udp_socket: socket.socket

    received_count: int = 0
    disconnect_count: int = 0


class ReceiverThread(threading.Thread):
    """
    全クライアントのUDPソケットをselectorsで監視する。

    5000クライアントだからといって
    5000スレッド作成するのではなく、
    1スレッドで多数のソケットを監視する。
    """

    def __init__(
        self,
        clients: list[LoadTestClient],
    ) -> None:
        super().__init__(daemon=True)

        self.clients = clients
        self.stop_event = threading.Event()

        self.error: Exception | None = None

        self.first_receive_time: float | None = None
        self.last_receive_time: float | None = None

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            with selectors.DefaultSelector() as selector:

                for client in self.clients:
                    selector.register(
                        client.udp_socket,
                        selectors.EVENT_READ,
                        data=client,
                    )

                while not self.stop_event.is_set():

                    events = selector.select(timeout=0.05)

                    for key, _ in events:

                        client: LoadTestClient = key.data

                        while True:
                            try:
                                data, _ = client.udp_socket.recvfrom(
                                    MAX_UDP_RECEIVE_SIZE
                                )

                            except BlockingIOError:
                                break

                            current_time = time.perf_counter()

                            if self.first_receive_time is None:
                                self.first_receive_time = current_time

                            self.last_receive_time = current_time

                            if data == DISCONNECT_MESSAGE:
                                client.disconnect_count += 1
                            else:
                                client.received_count += 1

        except Exception as exc:
            self.error = exc


def request_token(
    operation: int,
    room_name: str,
    user_name: str,
    password: str,
) -> str:
    """
    TCPでルーム作成または参加を行い、
    state=2で返されたtokenを取得する。
    """

    operation_payload = json.dumps(
        {
            "user_name": user_name,
            "password": password,
        }
    ).encode("utf-8")

    request_packet = encode_packet(
        operation=operation,
        state=REQUEST_STATE,
        room_name=room_name,
        operation_payload_bytes=operation_payload,
    )

    with socket.create_connection(
        SERVER_ADDRESS,
        timeout=5.0,
    ) as tcp_socket:

        tcp_socket.sendall(request_packet)

        # -------------------------
        # state = 1
        # -------------------------

        response_header, _, response_payload = recv_tcrp_message(
            tcp_socket
        )

        if response_header.state != RESPONSE_STATE:
            raise RuntimeError(
                f"state=1ではありません: {response_header.state}"
            )

        # ステータスコードはバイナリ値
        status_code = int.from_bytes(
            response_payload,
            byteorder="big",
        )

        if status_code != StatusCode.SUCCESS:
            raise RuntimeError(
                f"TCP request failed: "
                f"room={room_name}, "
                f"user={user_name}, "
                f"status={status_code}"
            )

        # -------------------------
        # state = 2
        # -------------------------

        complete_header, _, token_bytes = recv_tcrp_message(
            tcp_socket
        )

        if complete_header.state != COMPLETE_STATE:
            raise RuntimeError(
                f"state=2ではありません: {complete_header.state}"
            )

        token = token_bytes.decode("utf-8")

        return token


def create_udp_client(
    user_name: str,
    room_name: str,
    token: str,
) -> LoadTestClient:
    """
    UDPソケットを作り、
    空メッセージを送ってUDPアドレスを登録する。
    """

    udp_socket = socket.socket(
        socket.AF_INET,
        socket.SOCK_DGRAM,
    )

    # 0を指定するとOSが空いているポート番号を割り当てる
    udp_socket.bind(
        (CLIENT_BIND_ADDRESS, 0)
    )

    register_packet = encode_udp_packet(
        room_name=room_name,
        token=token,
        message="",
    )

    udp_socket.sendto(
        register_packet,
        SERVER_ADDRESS,
    )

    # selectorsで使用するためnon-blockingにする
    udp_socket.setblocking(False)

    return LoadTestClient(
        user_name=user_name,
        room_name=room_name,
        token=token,
        udp_socket=udp_socket,
    )


def setup_clients() -> list[LoadTestClient]:
    """
    全ルーム・全クライアントを作成する。

    この処理は負荷テストの時間測定には含めない。
    """

    clients: list[LoadTestClient] = []

    # テストを再実行してもルーム名が衝突しないようにする
    run_id = str(time.time_ns())[-8:]

    setup_start = time.perf_counter()

    for room_index in range(ROOM_COUNT):

        room_name = (
            f"load-room-{run_id}-{room_index}"
        )

        password = ""

        # =========================
        # Host
        # =========================

        host_name = (
            f"user-{room_index}-0"
        )

        host_token = request_token(
            operation=CREATE_ROOM,
            room_name=room_name,
            user_name=host_name,
            password=password,
        )

        host_client = create_udp_client(
            user_name=host_name,
            room_name=room_name,
            token=host_token,
        )

        clients.append(host_client)

        # =========================
        # Participants
        # =========================

        for user_index in range(
            1,
            USERS_PER_ROOM,
        ):

            user_name = (
                f"user-{room_index}-{user_index}"
            )

            token = request_token(
                operation=JOIN_ROOM,
                room_name=room_name,
                user_name=user_name,
                password=password,
            )

            client = create_udp_client(
                user_name=user_name,
                room_name=room_name,
                token=token,
            )

            clients.append(client)

        completed_rooms = room_index + 1

        if (
            completed_rooms % 10 == 0
            or completed_rooms == ROOM_COUNT
        ):
            print(
                f"setup: "
                f"{completed_rooms}/{ROOM_COUNT} rooms "
                f"({len(clients)} clients)"
            )

    setup_elapsed = (
        time.perf_counter()
        - setup_start
    )

    print()
    print(
        f"Setup completed: "
        f"{len(clients)} clients "
        f"in {setup_elapsed:.3f} sec"
    )

    # UDPにはACKがないため、
    # 登録パケットが処理される時間を与える
    time.sleep(
        REGISTRATION_WAIT_SECONDS
    )

    return clients


def run_load_test(
    clients: list[LoadTestClient],
) -> None:
    """
    指定された送信レートでUDPメッセージを送り、
    packets/secと受信数を測定する。

    各クライアントの送信タイミングを分散させ、
    一斉送信によるバーストを避ける。
    """

    # =============================
    # 受信処理を開始
    # =============================

    receiver_thread = ReceiverThread(
        clients
    )

    receiver_thread.start()

    # 受信スレッドが起動するまで少し待つ
    time.sleep(0.1)

    # =============================
    # 各クライアント用の
    # UDPパケットを事前に作成
    # =============================

    packets: dict[int, bytes] = {}

    for client in clients:
        packets[id(client)] = encode_udp_packet(
            room_name=client.room_name,
            token=client.token,
            message=LOAD_TEST_MESSAGE,
        )

    sent_count = 0
    send_error_count = 0

    # =============================
    # 目標送信レート
    # =============================

    # 例:
    #
    # 250 clients × 2 msg/sec
    # = 500 packets/sec
    target_input_rate = (
        len(clients)
        * MESSAGES_PER_CLIENT_PER_SECOND
    )

    # 例:
    #
    # 500 packets/sec × 5 sec
    # = 2500 packets
    total_messages = (
        target_input_rate
        * TEST_DURATION_SECONDS
    )

    # =============================
    # 負荷テスト開始
    # =============================

    start_time = time.perf_counter()

    try:

        for message_index in range(
            total_messages
        ):

            # =================================
            # 各送信を均等な間隔にする
            # =================================
            #
            # 500 packets/secの場合
            #
            # 1 / 500
            # = 0.002秒
            #
            # 約2ms間隔で1パケット送る

            target_time = (
                start_time
                + message_index
                / target_input_rate
            )

            remaining_time = (
                target_time
                - time.perf_counter()
            )

            if remaining_time > 0:
                time.sleep(
                    remaining_time
                )

            # =================================
            # 送信するクライアントを
            # 順番に選択
            # =================================
            #
            # user0
            # user1
            # user2
            # ...
            # user249
            # user0
            # ...

            client = clients[
                message_index
                % len(clients)
            ]

            try:

                client.udp_socket.sendto(
                    packets[id(client)],
                    SERVER_ADDRESS,
                )

                sent_count += 1

            except (
                BlockingIOError,
                OSError,
            ):

                send_error_count += 1

        # =============================
        # 指定したテスト時間まで待つ
        # =============================

        target_end_time = (
            start_time
            + TEST_DURATION_SECONDS
        )

        remaining_time = (
            target_end_time
            - time.perf_counter()
        )

        if remaining_time > 0:
            time.sleep(
                remaining_time
            )

        send_elapsed = (
            time.perf_counter()
            - start_time
        )

        # =============================
        # 最後のリレーパケットが
        # 到着する時間を与える
        # =============================

        time.sleep(
            RECEIVE_GRACE_SECONDS
        )

    finally:

        # =============================
        # 受信スレッド終了
        # =============================

        receiver_thread.stop()
        receiver_thread.join()

    # 受信スレッド内でエラーが
    # 発生していないか確認
    if receiver_thread.error is not None:

        raise RuntimeError(
            "UDP receiver threadで"
            "エラーが発生しました。"
        ) from receiver_thread.error

    # =============================
    # 受信パケット総数
    # =============================

    received_count = sum(
        client.received_count
        for client in clients
    )

    disconnect_count = sum(
        client.disconnect_count
        for client in clients
    )

    # =============================
    # 期待されるリレー数
    # =============================
    #
    # 10人ルームの場合
    #
    # 1人が送信
    # ↓
    # 残り9人へリレー
    #
    # sent_count × 9

    expected_relay_count = (
        sent_count
        * (USERS_PER_ROOM - 1)
    )

    # =============================
    # 欠損パケット
    # =============================

    missing_count = max(
        expected_relay_count
        - received_count,
        0,
    )

    # =============================
    # 想定より余分に受信したパケット
    # =============================

    extra_count = max(
        received_count
        - expected_relay_count,
        0,
    )

    # =============================
    # 実際の入力レート
    # =============================

    input_packets_per_second = (
        sent_count
        / send_elapsed
    )

    # =============================
    # 配信成功率
    # =============================

    delivery_rate = (
        received_count
        / expected_relay_count
        * 100
        if expected_relay_count > 0
        else 0
    )

    # =============================
    # 結果表示
    # =============================

    print()
    print("=" * 60)
    print("Stage 2 Load Test Result")
    print("=" * 60)

    print(
        f"Rooms                  : "
        f"{ROOM_COUNT}"
    )

    print(
        f"Users per room         : "
        f"{USERS_PER_ROOM}"
    )

    print(
        f"Total clients          : "
        f"{len(clients)}"
    )

    print(
        f"Messages/client/sec    : "
        f"{MESSAGES_PER_CLIENT_PER_SECOND}"
    )

    print(
        f"Test duration          : "
        f"{TEST_DURATION_SECONDS} sec"
    )

    print("-" * 60)

    print(
        f"Target input rate      : "
        f"{target_input_rate:,.0f} packets/sec"
    )

    print(
        f"Sent packets           : "
        f"{sent_count:,}"
    )

    print(
        f"Send errors            : "
        f"{send_error_count:,}"
    )

    print(
        f"Actual input rate      : "
        f"{input_packets_per_second:,.2f} packets/sec"
    )

    print("-" * 60)

    print(
        f"Expected relay packets : "
        f"{expected_relay_count:,}"
    )

    print(
        f"Received relay packets : "
        f"{received_count:,}"
    )

    print(
        f"Missing relay packets  : "
        f"{missing_count:,}"
    )

    print(
        f"Extra relay packets    : "
        f"{extra_count:,}"
    )

    print(
        f"Delivery rate          : "
        f"{delivery_rate:.4f}%"
    )

    print(
        f"Disconnect messages    : "
        f"{disconnect_count:,}"
    )

    print("-" * 60)

    # =============================
    # 10,000 packets/sec判定
    # =============================

    if target_input_rate >= 10_000:

        if input_packets_per_second >= 10_000:

            print(
                "10,000 packets/sec以上の"
                "入力負荷を生成できました。"
            )

        else:

            print(
                "10,000 packets/secに"
                "到達していません。"
            )

    else:

        print(
            "現在は10,000 packets/sec未満の"
            "テスト設定です。"
        )

    print("=" * 60)

def close_clients(
    clients: list[LoadTestClient],
) -> None:

    for client in clients:
        try:
            client.udp_socket.close()

        except OSError:
            pass


def main() -> None:

    clients: list[LoadTestClient] = []

    print("Stage 2 load testを開始します。")
    print()

    print(
        f"{ROOM_COUNT} rooms × "
        f"{USERS_PER_ROOM} users × "
        f"{MESSAGES_PER_CLIENT_PER_SECOND} msg/sec"
    )

    print()

    try:

        # TCPによる準備
        clients = setup_clients()

        # UDP負荷テスト
        run_load_test(
            clients
        )

    except KeyboardInterrupt:
        print(
            "\nLoad testを中断しました。"
        )

    except OSError as exc:

        # Linuxのopen files上限
        if exc.errno == 24:
            print()
            print(
                "開けるソケット数の"
                "上限に達しました。"
            )
            print(
                "`ulimit -n` で"
                "上限を確認してください。"
            )

        raise

    finally:

        close_clients(
            clients
        )


if __name__ == "__main__":
    main()