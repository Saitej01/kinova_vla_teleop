# test_client.py
import socket, struct
s = socket.create_connection(("127.0.0.1", 5005))
s.sendall(struct.pack("<fff", 0.0, 0.0, 0.0))   # zero force; only use ±1 N when testing forces
f = s.makefile("r")
for line in f:
    print(line.strip())      # x,y,z,rx,ry,rz,button
