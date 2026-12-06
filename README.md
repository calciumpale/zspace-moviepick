# 极空间选片——直达影视

**v0.5.0** · 在自己的 NAS 上浏览影视片单、查找片源和管理下载。

打开应用先看「新片速递」，浏览最近两个月上映或首播的电影和电视剧。也可以切换到国产影视、Netflix、豆瓣高分、IMDb、Apple 电影榜和 TVmaze 剧集。支持按科幻、悬疑、爱情等题材筛选，按时间或评分排序，向下滚动继续加载。

- 可将有下载授权的直链作品保存到「电影」或「电视剧」目录。支持 HTTP 断点续传及分段下载，分段数取决于来源的 HTTP Range 支持。
- 下载任务、已核验的片单缓存和授权保存在安装者自己的 NAS。各片单在首次启动后由 NAS 后台拉取，以后每天 **北京时间 22:00** 更新。遇到来源限流或超时时，页面可以继续使用已有的片单。
- 原生磁力下载、PanSou、Prowlarr、夸克桥接为可选接入。配置和限制见[下载与片源接入](docs/download-sources.md)。

## 在极空间上安装

[下载 v0.5.0 安装包](https://github.com/calciumpale/zspace-moviepick/releases/tag/v0.5.0)

需要能运行 Docker Compose 的极空间、管理员权限，以及两个允许容器写入的影视目录。极空间 Z4Pro+ 可使用 Compose。原生磁力接入脚本使用极空间官方 Linux x86-64 CLI。

1. 解压安装包，把整个目录上传到 NAS 的 Docker 项目目录。保留 `Dockerfile`、`compose.yaml`、Python 文件和 `static/` 等相对位置。
2. 创建 `media/电影` 和 `media/电视剧`，或者准备自己已有的两个影视目录。
3. 在极空间电脑端打开 **Docker → Compose → 新增项目**，选择上传的目录并加载 `compose.yaml`。在项目配置顶部的 `x-install` 填好自己的 NAS 局域网 IP。把 `bind-ip` 和 `hosts` 都改成这个 IP。使用已有影视目录时，也把 `movies` 和 `tv` 改为 NAS 上对应的绝对路径。保留各行的 `&` 锚点。

   使用项目内影视目录时，可以参考这份配置。示例 IP 是 `192.0.2.10`。

   ```yaml
   x-install:
     bind-ip: &bind_ip "192.0.2.10"
     port: &port "18506"
     hosts: &hosts "192.0.2.10"
     movies: &movies "./media/电影"
     tv: &tv "./media/电视剧"
   ```

4. 构建并启动项目。首次构建需要联网下载 Python 镜像和依赖。容器显示正常后，打开 `http://你的NAS局域网IP:18506`。
5. 手机外网访问可使用极空间的**远程访问**，添加上述局域网地址，再将入口加到 App 首页。它沿用极空间的访问权限，部署时应避免把容器端口直接暴露到公网。

若图形界面无法从项目目录构建镜像，可通过已经启用的 NAS 终端，在解压目录执行以下命令。

```sh
cp .env.example .env
mkdir -p 'media/电影' 'media/电视剧'
# 先编辑 .env，把示例地址换成实际 NAS 地址
docker compose up -d --build
```

## 日常使用

1. 从「新片速递」或任一片单选片，也可以搜索中英文片名。
2. 点作品的「查片源」。有可用直链或已接通的下载来源时，可选文件和保存分类后提交。
3. 在「下载任务」看进度。将对应目录添加到极影视的影视库后，可以在极影视浏览已入库的文件。

海报、档期和评分来自各自片单。首次打开时，条目会随各来源返回逐步出现。作品是否能下载，以查询到的来源和授权为准。

## 常见问题

- **页面提示访问地址未获允许**：确认访问地址的主机名或 IP 和 `hosts` 一致，且 `bind-ip` 是 NAS 的局域网地址。通过额外的局域网主机名访问时，可把它加到逗号分隔的 `hosts` 中。
- **首次启动片单还在准备**：查看 Compose 的容器日志。IMDb 官方数据首次拉取可能需要数百 MB。其他来源先完成时可以先浏览。
- **挂载目录写入失败**：检查 NAS 的两个目录已存在，并允许容器写入。Docker 宿主机路径和极空间客户端里的显示路径格式可能不同。
- **更新版本**：先备份项目配置及数据卷，再使用新版文件构建并启动同一个 Compose 项目，保留现有 `state` 数据卷和影视目录的映射。

服务排障、基准复测与架构取舍见[核心重构与验收](docs/core-refactor.md)。

## 数据来源

发布包包含应用和来源适配代码，安装时在本机获取片单。下载请使用你有权保存的媒体。

- IMDb 数据仅用于个人非商业用途，相关许可见官方说明。 [IMDb 非商业数据集](https://developer.imdb.com/non-commercial-datasets/) · [IMDb 数据使用说明](https://help.imdb.com/article/imdb/general-information/can-i-use-imdb-data-in-my-software/G5JTRESSHJBBHTGX)
- TVmaze 数据在片单内标注来源，适用 CC BY-SA 4.0。 [TVmaze API](https://www.tvmaze.com/api#licensing) · [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/)
- 其他片单按对应公开页面拉取，具体内容和可用性随地区和来源变化。 [Netflix 香港公开片单](https://www.netflix.com/hk/browse/genre/839338) · [Apple 电影榜](https://itunes.apple.com/us/rss/topmovies/limit=100/json) · [豆瓣电影](https://movie.douban.com/) · [爱奇艺榜单](https://www.iq.com/wiki/zh_cn/ranking)
