import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import './styles/v4.css'

const app = createApp(App)
app.use(createPinia())
app.mount('#app')

