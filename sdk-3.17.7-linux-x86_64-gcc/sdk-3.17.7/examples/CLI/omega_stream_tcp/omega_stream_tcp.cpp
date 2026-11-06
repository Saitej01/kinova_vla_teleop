// omega_stream_tcp_threaded.cpp
// Threaded TCP server for Omega.7.
// - Receives forces (3 floats little-endian) from a TCP client and updates a shared last_force.
// - A high-priority haptics thread continuously calls dhdSetForce(last_force) at ~1 kHz.
// - Streams pose back to client as CSV "x,y,z,rx,ry,rz\n".
//
// Build example (dynamic):
// g++ omega_stream_tcp_threaded.cpp -o omega_stream_tcp \
//     -I../include -L../lib/release/lin-x86_64-gcc -ldhd -ldrd -lpthread
//
// If linking statically and needing USB symbols add -lusb-1.0
//
// Safety notes:
//  - Start the client with small forces (±1-2 N).
//  - Ensure device is powered, calibrated, and not in safety lock.
//  - If the device doesn't support orientation, rx,ry,rz will be 0.
//
// Author: ChatGPT (patched for your setup)
#include <iostream>
#include <vector>
#include <string>
#include <cstring>
#include <cstdio>
#include <cerrno>
#include <unistd.h>
#include <fcntl.h>
#include <arpa/inet.h>
#include <sys/select.h>
#include <pthread.h>
#include <atomic>
#include <signal.h>
#include <dhdc.h>

#define PORT 5005

static std::atomic<float> last_fx(0.0f);
static std::atomic<float> last_fy(0.0f);
static std::atomic<float> last_fz(0.0f);
static std::atomic<bool> running(true);
static int client_sock = -1;
static int server_sock = -1;

static inline float clampf(float v, float lo, float hi) {
    return (v < lo) ? lo : (v > hi) ? hi : v;
}

void set_nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags >= 0) fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

void* haptics_thread(void* arg) {
    // Enable force rendering
    if (dhdEnableForce(DHD_ON) < 0) {
        std::cerr << "haptics_thread: failed to enable forces (" << dhdErrorGetLastStr() << ")" << std::endl;
        running = false;
        return nullptr;
    }
    // Optionally enable gravity compensation (ignore errors)
    dhdSetGravityCompensation(DHD_ON);

    // Main haptics loop: re-apply the last force at ~1 kHz
    while (running.load()) {
        float fx = last_fx.load();
        float fy = last_fy.load();
        float fz = last_fz.load();

        // Optional device-side clamp for safety (device max ~10 N)
        fx = clampf(fx, -10.0f, 10.0f);
        fy = clampf(fy, -10.0f, 10.0f);
        fz = clampf(fz, -10.0f, 10.0f);

        if (dhdSetForceAndGripperForce(fx, fy, fz, 0.0) < 0) {
            std::cerr << "haptics_thread: dhdSetForceAndGripperForce error (" << dhdErrorGetLastStr() << ")" << std::endl;
            // don't necessarily stop; just log
        }

        // Sleep ~1 ms (1 kHz). dhdSleep expects seconds (double).
        dhdSleep(0.001);
    }

    // zero forces on exit
    dhdSetForce(0.0, 0.0, 0.0);
    dhdEnableForce(DHD_OFF);
    return nullptr;
}

void sigint_handler(int) {
    running = false;
    if (client_sock >= 0) close(client_sock);
    if (server_sock >= 0) close(server_sock);
    dhdSetForce(0.0, 0.0, 0.0);
    dhdClose();
    exit(0);
}

int main() {
    signal(SIGINT, sigint_handler);
    std::cout << "omega_stream_tcp_threaded starting..." << std::endl;

    // Open device
    if (dhdOpen() < 0) {
        std::cerr << "Error: cannot open Omega device (" << dhdErrorGetLastStr() << ")" << std::endl;
        return -1;
    }
    std::cout << "Opened device: " << dhdGetSystemName(0) << std::endl;

    // if (dhdEmulateButton(DHD_OFF) < 0) {
    //     std::cerr << "Warning: cannot disable button emulation (" << dhdErrorGetLastStr() << ")" << std::endl;
    // }
    // Initialize server socket
    server_sock = socket(AF_INET, SOCK_STREAM, 0);
    if (server_sock < 0) {
        perror("socket");
        dhdClose();
        return -1;
    }
    int opt = 1;
    setsockopt(server_sock, SOL_SOCKET, SO_REUSEADDR | SO_REUSEPORT, &opt, sizeof(opt));

    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = INADDR_ANY;
    addr.sin_port = htons(PORT);

    if (bind(server_sock, (struct sockaddr*)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(server_sock);
        dhdClose();
        return -1;
    }

    if (listen(server_sock, 1) < 0) {
        perror("listen");
        close(server_sock);
        dhdClose();
        return -1;
    }

    std::cout << "Waiting for connection on port " << PORT << " ..." << std::endl;
    socklen_t len = sizeof(addr);
    client_sock = accept(server_sock, (struct sockaddr*)&addr, &len);
    if (client_sock < 0) {
        perror("accept");
        close(server_sock);
        dhdClose();
        return -1;
    }
    std::cout << "Client connected." << std::endl;

    set_nonblocking(client_sock);

    // Start the haptics thread
    pthread_t hthread;
    if (pthread_create(&hthread, nullptr, haptics_thread, nullptr) != 0) {
        std::cerr << "Failed to create haptics thread" << std::endl;
        close(client_sock);
        close(server_sock);
        dhdClose();
        return -1;
    }

    // Main loop: receive forces and stream pose
    std::vector<char> inbuf;
    inbuf.reserve(1024);

    while (running.load()) {
        // Receive available bytes
        char buffer[512];
        ssize_t n = recv(client_sock, buffer, sizeof(buffer), 0);
        if (n > 0) {
            inbuf.insert(inbuf.end(), buffer, buffer + n);
        } else if (n == 0) {
            std::cerr << "Client disconnected." << std::endl;
            running = false;
            break;
        } else {
            if (errno != EAGAIN && errno != EWOULDBLOCK) {
                perror("recv");
                running = false;
                break;
            }
        }

        // Process full force packets (12 bytes: 3 floats little-endian)
        while (inbuf.size() >= 12) {
            float fx, fy, fz;
            memcpy(&fx, &inbuf[0], 4);
            memcpy(&fy, &inbuf[4], 4);
            memcpy(&fz, &inbuf[8], 4);
            inbuf.erase(inbuf.begin(), inbuf.begin() + 12);

            // Update shared last force (apply any sender-side scaling assumptions)
            last_fx.store(fx);
            last_fy.store(fy);
            last_fz.store(fz);

            std::cout << "Received force: " << fx << " " << fy << " " << fz << std::endl;
        }

        // Sample pose and send CSV
        double x=0,y=0,z=0,rx=0,ry=0,rz=0;
        double R[3][3] = {{1,0,0},{0,1,0},{0,0,1}};
        if (dhdGetPosition(&x, &y, &z) < 0) {
            std::cerr << "dhdGetPosition error (" << dhdErrorGetLastStr() << ")" << std::endl;
        }
        if (dhdGetOrientationRad(&rx, &ry, &rz) < 0) {
            // orientation unsupported: keep zeros
        }
        if (dhdGetOrientationFrame(R) < 0) {
            std::cerr << "dhdGetOrientationFrame error (" << dhdErrorGetLastStr() << ")" << std::endl;
        }
        double grip = 0.0;
        if (dhdGetGripperAngleRad(&grip) < 0) {
            // keep 0.0 if the read fails
        }

        // int button = 0;
        // if (dhdGetButton(0) > 0) {
        //     button = 1;
        // }

        // char line[160];
        // int llen = snprintf(line, sizeof(line),
        //                     "%.6f,%.6f,%.6f,%.6f,%.6f,%.6f,%d\n",
        //                     (float)x, (float)y, (float)z,
        //                     (float)rx, (float)ry, (float)rz,
        //                     button);

        char line[512];
        int llen = snprintf(line, sizeof(line),
                            "%.6f,%.6f,%.6f,%.6f,%.6f,%.6f,"
                            "%.6f,%.6f,%.6f,%.6f,%.6f,%.6f,%.6f,%.6f,%.6f,%.6f\n",
                            x, y, z, rx, ry, rz,
                            R[0][0], R[0][1], R[0][2],
                            R[1][0], R[1][1], R[1][2],
                            R[2][0], R[2][1], R[2][2], grip);

        if (llen > 0) {
            ssize_t s = send(client_sock, line, (size_t)llen, MSG_NOSIGNAL);
            if (s < 0 && errno != EAGAIN && errno != EWOULDBLOCK) {
                perror("send");
                running = false;
                break;
            }
        }

        // small sleep to limit CPU, main loop can be lower rate since haptics thread enforces 1kHz
        usleep(2000); // 2 ms -> ~500 Hz main loop
    }

    // Cleanup
    std::cout << "Shutting down..." << std::endl;
    running = false;
    pthread_join(hthread, nullptr);

    dhdSetForce(0.0, 0.0, 0.0);
    dhdClose();
    if (client_sock >= 0) close(client_sock);
    if (server_sock >= 0) close(server_sock);

    std::cout << "Exited cleanly." << std::endl;
    return 0;
}
