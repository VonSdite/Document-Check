import '@/features/reports/review'
import '@/features/reports/detail'
import '@/features/reports/model-output'
import { mountComponent } from '@/app/mount'
import SourceReview from '@/features/reports/SourceReview.vue'

const sourceRoot = document.querySelector<HTMLElement>('[data-source-review-root]')
if (sourceRoot?.dataset.sourceReviewUrl) {
  mountComponent(sourceRoot, SourceReview, { endpoint: sourceRoot.dataset.sourceReviewUrl })
}
