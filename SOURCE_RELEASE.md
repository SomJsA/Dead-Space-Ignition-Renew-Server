# Community server · 独立服务端

Python 3.10+ · [部署及 HTTPS / Deployment](deploy/README.zh-CN.md) · [协议 / Protocol](ROOM_API.md)

在独立目录解压，运行以下命令。测试使用临时数据库和回环地址。  
Extract into an empty folder. The server and test suite use the Python standard library.

```sh
python -m unittest discover -s tests -q
python run.py --host 127.0.0.1 --port 8787 --db data/leaderboard.sqlite3
```

客户端选择自定义服务器。仅在同一台测试机上使用回环地址。外部部署使用自己的 HTTPS 域名并按部署文档配置独立访问凭据。  
Choose Custom server in the client. Use loopback only for local tests. Configure your own HTTPS endpoint and access credentials before remote play.

```sh
python deploy/package.py dist/ignition-community-server.zip
```

服务器不需要游戏文件或设备存档。WebRTC 客户端桥接程序单独依赖 aiortc，本地局域网测试不需要该依赖。禁止把运行中的数据库、备份、密钥或用户记录复制到分发目录。  
The service needs no game data. The optional WebRTC client bridge uses aiortc. Keep live databases, backups, secrets and user records outside the distribution.
