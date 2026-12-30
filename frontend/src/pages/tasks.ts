import TaskComposer from '@/features/tasks/TaskComposer.vue'
import { readTaskComposer } from '@/features/tasks/contract'
import { mountComponent } from '@/app/mount'
import { setupActionMenus } from '@/components/ui/action-menu'
import '@/features/tasks/list'

const taskList = document.querySelector<HTMLElement>('[data-refresh-region="task-list"]')
if (taskList) setupActionMenus(taskList)

document.querySelectorAll<HTMLElement>('[data-component="task-composer"]').forEach((root) => {
  mountComponent(root, TaskComposer, { ...readTaskComposer(root) })
})
