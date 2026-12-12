/** Mount the access gate so local and remote sessions share one authenticated application entry. */
import { createApp } from 'vue';
import Access from './Access.vue';
import './style.css';

createApp(Access).mount('#app');
