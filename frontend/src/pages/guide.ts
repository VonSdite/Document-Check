import { mountComponent } from '@/app/mount'
import GuideDrawer from '@/features/guide/GuideDrawer.vue'

const root = document.querySelector<HTMLElement>('[data-guide-root]')
if (root?.dataset.guideUrl) mountComponent(root, GuideDrawer, { url: root.dataset.guideUrl })
