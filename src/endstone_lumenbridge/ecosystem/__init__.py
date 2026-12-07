"""依赖与分发生态：插件市场（marketplace）、Python 包管理（pip_manager）、
内嵌第三方库加载器（vendor）。

三者共同构成 LumenBridge 的"获取代码"通道——市场下载 zip 校验安装、pip
镜像装依赖、vendored lib 兜底无网络环境，彼此共享串行锁防并发写坏
site-packages。
"""
