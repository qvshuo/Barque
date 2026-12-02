<p align="center">
  <img src="app/static/logo.webp" alt="Barque logo" width="120">
</p>

# Barque

轻量自托管订阅提醒工具，在到期前通过 Bark 自动向 iPhone 推送通知。

支持多币种自动汇率折算人民币、按原付款日推进账期与本期已付标记、按时区定时去重提醒，以及 SQLite 单文件存储与 JSON 配置导入导出。

## 快速开始

```shell
git clone https://github.com/qvshuo/Barque.git --depth=1
cd Barque
cp docker-compose.example.yml docker-compose.yml
# 编辑 docker-compose.yml，修改 BARQUE_PASSWORD
docker compose up -d --build
```

打开 `http://localhost:8080`，登录后在「设置」页填写 Bark 推送地址即可。

更多说明（页面功能、HTTPS 反向代理配置、本地开发与测试）见 [配置与运行规范](docs/configuration.md)。
