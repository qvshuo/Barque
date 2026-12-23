<p align="center">
  <img src="app/static/logo.webp" alt="Barque logo" width="120">
</p>

# Barque

轻量自托管订阅提醒工具，在到期前通过 Bark 自动向 iPhone 推送通知。

## 快速开始

```shell
git clone https://github.com/qvshuo/Barque.git --depth=1
cd Barque
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

浏览器访问 `http://127.0.0.1:6730`，在「设置」页配置 Bark 推送地址并添加订阅即可。

更多说明见 [配置与运行规范](docs/configuration.md)。
