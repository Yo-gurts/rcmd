# musl_riscv64 — 板端内网穿透二进制（RISC-V 64）

CV180x / CV181x 等 **riscv64 + musl** 板子用的内网穿透客户端。ARM 板（CV184x）用
[`../musl_arm/`](../musl_arm/README.md) 里的版本，两者**不能互换**。

| 文件 | 体积 | 说明 |
|---|---|---|
| `rathole` | 2.4M | rathole v0.5.0（Rust），**本机交叉编译**：`--no-default-features --features embedded` + `--profile minimal`，静态链接、stripped。 |
| `riscv_linker` | — | 交叉编译用的 rust-lld 包装脚本（钉库搜索路径），非板端文件。 |

只收 rathole：ARM 侧的 frpc（14M）在 riscv64 上同样能跑但大 5 倍，板上内存紧张时不划算；
确有 frps dashboard 需求时自行下 frp 官方 `linux_riscv64` 包即可。

用法、配置字段、服务端安装方式见 [`../musl_arm/README.md`](../musl_arm/README.md)，把二进制路径换成本目录的对应文件。
已实测在 CV180ZB（kernel 5.10、musl riscv64）上运行。

## 交叉编译 rathole（riscv64 musl static）

rathole 官方 release 没有 riscv64 预编译包，需本地编译。要点：

```bash
rustup target add riscv64gc-unknown-linux-musl
git clone https://github.com/rapiz1/rathole && cd rathole
git checkout v0.5.0
cargo update -p time          # v0.5.0 锁的 time 0.3.29 在 rustc 1.8x+ 上编不过

# 关键：rust-lld 默认找不到 self-contained libc.a/libunwind.a 与工具链 libgcc_s.a，
# 必须用包装脚本把搜索路径钉住，并加 -no-pie（源 libc.a 非 PIC）
export CARGO_TARGET_RISCV64GC_UNKNOWN_LINUX_MUSL_LINKER=<本目录>/riscv_linker
export CARGO_TARGET_RISCV64GC_UNKNOWN_LINUX_MUSL_RUSTFLAGS="-Clinker-flavor=ld.lld -Clink-arg=-no-pie -Clink-self-contained=yes -Clink-arg=-lunwind"
cargo build --profile minimal --no-default-features --features embedded --target riscv64gc-unknown-linux-musl
```

- 不要用 CVITEK 的 `riscv64-unknown-linux-musl-gcc` 作 linker：其 binutils 太旧，报
  `Invalid or unknown z ISA extension: 'zifencei'`。
- 不要用默认 `features`（含 `tls`/`websocket`），会引入大量依赖且编译更难。

## 已在用项目

- `projects/cv181x_cv180x/zte/v410/v20261106`：overlay 集成 rathole，service `zte_ssh`、公网 port **5203**。
