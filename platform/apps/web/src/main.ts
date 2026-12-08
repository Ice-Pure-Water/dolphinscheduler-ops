import { VueQueryPlugin, QueryClient } from '@tanstack/vue-query'
import { createApp } from 'vue'
import App from './App.vue'
import router from './router'
import './style.css'

const app = createApp(App)
app.use(VueQueryPlugin, { queryClient: new QueryClient() })
app.use(router)
app.mount('#app')
