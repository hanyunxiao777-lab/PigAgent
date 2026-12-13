import { createApp } from 'vue'
import App from './App.vue'
import './style.css'

// 一个账号对应一个工作台，切换身份时销毁旧工作台及其事件订阅。
createApp(App).mount('#app')
