import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  build: {
    // 生产构建显式关闭 sourcemap，防止暴露原始 Vue/TS 源码（安全报告 C-5）
    sourcemap: false,
  },
  server: {
    port: 5173,
    // 允许经反向代理/域名映射访问（Vite 5.4+ 默认仅放行 localhost 与 IP）
    allowedHosts: ['zcznbf.zjwq.net'],
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8010',
        changeOrigin: true,
      },
    },
  },
})

