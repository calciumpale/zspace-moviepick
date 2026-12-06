# 下载与片源接入

## 默认直链

可以在搜索页查找开放授权作品。例如搜索 `Big Buck Bunny`，可用来检查片源、任务进度和入库路径。只有支持 HTTP Range 的来源才能使用并行分段，文件最终保存到已配置的分类目录。

## PanSou 和 Prowlarr

在自己控制的网络内部署其中一个服务。将服务地址写入本地 `.env`，或者在极空间的 Compose 配置里填写同名环境变量。容器内的 `localhost` 指向「直达影视」容器自身。另一个容器可以用同一 Docker 网络中的服务名，使用 NAS 局域网地址时要带上服务端口。

- **PanSou**：设置 `DIRECT_PICK_PANSOU_URL` 为服务根地址。适配器读取其中的磁力候选。
- **Prowlarr**：设置 `DIRECT_PICK_PROWLARR_URL`。在本地创建一个 JSON 文件，把它以只读方式挂到容器路径（例如 `/config/prowlarr.json`），将这个容器路径填入 `DIRECT_PICK_PROWLARR_PROVIDER_FILE`。在 Prowlarr 里启用你有权使用的索引器，再参考下方格式加入数字 ID。

  ```json
  {
    "api_key": "从自己的 Prowlarr 填入 API Key",
    "indexers": {"自选索引器": 1}
  }
  ```

  在 `services.direct-pick.volumes` 下添加该文件的映射，例如 `./config/prowlarr.json:/config/prowlarr.json:ro`。把带真实凭据的文件留在 NAS 上。

## 极空间原生磁力下载

支持极空间官方 Linux x86-64 CLI 的设备可以接入。先启用一个磁力搜索服务。在 Compose 项目目录运行以下命令。

```sh
docker compose exec direct-pick python -B native_setup.py login /data/native
```

如果从极空间 Docker 页面打开了容器终端，直接运行以下命令。

```sh
python -B native_setup.py login /data/native
```

按终端提示在极空间官方页面完成授权。在本地配置以下环境变量，然后重新创建服务。

```dotenv
DIRECT_PICK_NATIVE_BIN=/data/native/zspace-cli-v0.3.11-linux-x64
DIRECT_PICK_NATIVE_HOME=/data/native/oauth
DIRECT_PICK_NATIVE_MOVIES=/sata1/my/data/影视库/电影
DIRECT_PICK_NATIVE_TV=/sata1/my/data/影视库/电视剧
```

电影和电视剧路径是示例。请填写自己的极空间原生下载路径，并确认它们与 Compose 挂载到 `/media/movies` 和 `/media/tv` 的目录分别指向同一处。固件如果在任务列表返回形如 `/tmp/zfsv3/存储池/所有者编号/data/…` 的内部路径，可将实际的数字所有者编号填入 `DIRECT_PICK_NATIVE_OWNER_ID`。

公开 Tracker 默认为关闭，可在单条磁力任务中控制。开启时，该 Tracker 会收到此任务的文件指纹和出口 IP，速度取决于可连接的节点。

## 夸克桥接

如果已部署与 `quark_bridge.py` 兼容的桥接服务，将它的 Unix Socket 目录挂载给「直达影视」，再把容器内的 Socket 路径填进 `DIRECT_PICK_QUARK_BRIDGE`。公开安装包提供客户端适配器，桥接服务和夸克登录由安装者在自己的 NAS 上配置。
