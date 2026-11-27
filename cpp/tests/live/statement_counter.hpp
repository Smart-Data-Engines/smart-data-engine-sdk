#pragma once

/// A proxy in front of PostgreSQL that counts the statements its clients send: each simple query
/// (`Q`) and each execution of the extended protocol (`B`, a bind) once the startup is over. The
/// client must not ask for TLS (`sslmode=disable`), or the stream would not be readable here. Every
/// connection is relayed on a thread of its own, both ways, until either end closes it.

#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace sde::live {

class StatementCounter {
 public:
  StatementCounter(std::string upstream_host, std::string upstream_port)
      : host_(std::move(upstream_host)), upstream_(std::move(upstream_port)) {
    listener_ = ::socket(AF_INET, SOCK_STREAM, 0);
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    ::bind(listener_, reinterpret_cast<sockaddr*>(&address), sizeof address);
    socklen_t length = sizeof address;
    ::getsockname(listener_, reinterpret_cast<sockaddr*>(&address), &length);
    port_ = ntohs(address.sin_port);
    ::listen(listener_, 8);
    acceptor_ = std::thread([this] { serve(); });
  }
  ~StatementCounter() {
    ::shutdown(listener_, SHUT_RDWR);
    ::close(listener_);
    acceptor_.join();
    const std::lock_guard<std::mutex> lock(mutex_);
    for (std::thread& relay : relays_) relay.join();
  }
  StatementCounter(const StatementCounter&) = delete;
  StatementCounter& operator=(const StatementCounter&) = delete;

  [[nodiscard]] int port() const noexcept { return port_; }
  /// The statements every client has sent so far.
  [[nodiscard]] std::size_t statements() const noexcept { return statements_.load(); }

 private:
  /// The client's half of the protocol, message by message: the untyped startup packets first (an
  /// SSL or GSS request, then the startup message), then typed messages.
  struct Reader {
    explicit Reader(std::atomic<std::size_t>& counted) : counted_(counted) {}
    void feed(const char* data, std::size_t size) {
      pending_.append(data, size);
      while (true) {
        if (startup_) {
          if (pending_.size() < 8) return;
          const std::uint32_t length = word(0);
          const std::uint32_t code = word(4);
          if (pending_.size() < length) return;
          pending_.erase(0, length);
          if (code != 80877103U && code != 80877104U) startup_ = false;  // SSL, GSS requests
        } else {
          if (pending_.size() < 5) return;
          const char type = pending_[0];
          const std::size_t length = std::size_t{1} + word(1);
          if (pending_.size() < length) return;
          if (type == 'Q' || type == 'B') ++counted_;
          pending_.erase(0, length);
        }
      }
    }

   private:
    [[nodiscard]] std::uint32_t word(std::size_t at) const {
      std::uint32_t out = 0;
      for (std::size_t i = 0; i < 4; ++i) {
        out = (out << 8U) | static_cast<std::uint8_t>(pending_[at + i]);
      }
      return out;
    }

    std::atomic<std::size_t>& counted_;
    std::string pending_;
    bool startup_ = true;
  };

  [[nodiscard]] int upstream() const {
    addrinfo hints{};
    hints.ai_family = AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    addrinfo* found = nullptr;
    if (::getaddrinfo(host_.c_str(), upstream_.c_str(), &hints, &found) != 0) return -1;
    const int socket = ::socket(found->ai_family, found->ai_socktype, found->ai_protocol);
    const bool connected = socket >= 0 && ::connect(socket, found->ai_addr, found->ai_addrlen) == 0;
    ::freeaddrinfo(found);
    if (!connected && socket >= 0) ::close(socket);
    return connected ? socket : -1;
  }

  static bool send_all(int socket, const char* data, std::size_t size) {
    std::size_t sent = 0;
    while (sent < size) {
      const ssize_t wrote = ::send(socket, data + sent, size - sent, MSG_NOSIGNAL);
      if (wrote <= 0) return false;
      sent += static_cast<std::size_t>(wrote);
    }
    return true;
  }

  void relay(int client) {
    const int server = upstream();
    if (server < 0) {
      ::close(client);
      return;
    }
    Reader reader(statements_);
    pollfd ends[2] = {{client, POLLIN, 0}, {server, POLLIN, 0}};
    char buffer[65536];
    bool open = true;
    while (open && ::poll(ends, 2, -1) > 0) {
      for (int side = 0; side < 2 && open; ++side) {
        if ((ends[side].revents & (POLLIN | POLLHUP | POLLERR)) == 0) continue;
        const ssize_t got = ::recv(ends[side].fd, buffer, sizeof buffer, 0);
        if (got <= 0) {
          open = false;
          break;
        }
        const auto size = static_cast<std::size_t>(got);
        if (side == 0) reader.feed(buffer, size);
        open = send_all(ends[1 - side].fd, buffer, size);
      }
    }
    ::close(server);
    ::close(client);
  }

  void serve() {
    while (true) {
      const int client = ::accept(listener_, nullptr, nullptr);
      if (client < 0) return;
      const std::lock_guard<std::mutex> lock(mutex_);
      relays_.emplace_back([this, client] { relay(client); });
    }
  }

  std::string host_;
  std::string upstream_;
  int listener_ = -1;
  int port_ = 0;
  std::atomic<std::size_t> statements_{0};
  std::mutex mutex_;
  std::vector<std::thread> relays_;
  std::thread acceptor_;
};

}  // namespace sde::live
