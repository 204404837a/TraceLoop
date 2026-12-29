# 订单服务启动样例

这是一个单模块 Spring Boot 4.0.6 Web 服务，Java 编译目标为 17。它只提供一条固定数据的只读接口，不依赖数据库。实际构建和运行已用 JDK 25、Maven 3.9.9 验证。

只读接口 `GET /api/info` 预期 HTTP 200 和 `{"service":"orders-api"}`。由助手启动时同时核对 `X-TraceLoop-Instance` 响应头。

在 TraceLoop 仓库根目录运行以下命令，将本样例指定为受信项目。

```powershell
python start.py --startup-project ".\examples\orders-api"
```

打开启动助手，选择本地项目。离线构建需要 Maven 本地仓库已有相关依赖与插件。确认应用实际选定的端口后，打开对应的 `/api/info` 路径。

如需在样例目录单独验证，可依次运行以下命令。

```powershell
mvn -o package
java -jar target/orders-api-1.0.0.jar --server.port=8081
```

访问 <http://127.0.0.1:8081/api/info>，应得到 HTTP 200 和 `{"service":"orders-api"}`。若 8081 已有服务，请选用其他空闲端口。应用强制绑定到 `127.0.0.1`。在启动它的终端按 Ctrl+C 结束手动运行的样例。
