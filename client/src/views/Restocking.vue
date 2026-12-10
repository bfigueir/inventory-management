<template>
  <div class="restocking">
    <div class="page-header">
      <h2>{{ t('restocking.title') }}</h2>
      <p>{{ t('restocking.description') }}</p>
    </div>

    <div v-if="initialLoading" class="loading">{{ t('common.loading') }}</div>
    <div v-else-if="error" class="error">{{ error }}</div>
    <div v-else>
      <div class="card budget-card">
        <div class="budget-row">
          <label for="budget-slider" class="budget-label">{{ t('restocking.budgetSlider') }}</label>
          <span class="budget-readout">{{ formatMoney(budget) }}</span>
        </div>
        <input
          id="budget-slider"
          v-model.number="budget"
          type="range"
          min="0"
          :max="sliderMax"
          step="50"
          class="budget-slider"
        />
        <div class="budget-scale">
          <span>{{ formatMoney(0) }}</span>
          <span>{{ formatMoney(sliderMax) }}</span>
        </div>
      </div>

      <div class="stats-grid">
        <div class="stat-card info">
          <div class="stat-label">{{ t('restocking.budget') }}</div>
          <div class="stat-value">{{ formatMoney(budget) }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">{{ t('restocking.selectedTotal') }}</div>
          <div class="stat-value">{{ formatMoney(selectedTotal) }}</div>
        </div>
        <div class="stat-card success">
          <div class="stat-label">{{ t('restocking.remainingBudget') }}</div>
          <div class="stat-value">{{ formatMoney(remaining) }}</div>
        </div>
        <div class="stat-card warning">
          <div class="stat-label">{{ t('restocking.orderLeadTime') }}</div>
          <div class="stat-value">{{ t('restocking.days', { count: orderLeadTime }) }}</div>
        </div>
      </div>

      <div v-if="orderResult" class="confirmation" role="status">
        <strong>{{ t('restocking.success') }}</strong>
        <span>{{ t('restocking.orderNumber') }}: {{ orderResult.order_number }}</span>
        <span>{{ t('restocking.expectedDelivery') }}: {{ formatDate(orderResult.expected_delivery) }}</span>
        <router-link to="/orders">{{ t('restocking.viewOrders') }}</router-link>
      </div>
      <div v-if="submitError" class="error" role="alert">{{ submitError }}</div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">{{ t('restocking.recommendedItems') }} ({{ items.length }})</h3>
          <button
            class="place-order-btn"
            :disabled="!canPlaceOrder"
            @click="placeOrder"
          >
            {{ submitting ? t('restocking.placingOrder') : t('restocking.placeOrder') }}
          </button>
        </div>

        <div v-if="refreshError" class="error refresh-error" role="alert">{{ refreshError }}</div>
        <div v-if="refreshing && items.length === 0" class="loading">{{ t('common.loading') }}</div>
        <div v-else-if="items.length === 0" class="empty-state">{{ t('restocking.empty') }}</div>
        <div v-else class="table-container" :class="{ stale: refreshing }">
          <table>
            <thead>
              <tr>
                <th class="col-check">
                  <input
                    type="checkbox"
                    :checked="allSelected"
                    :aria-label="t('restocking.table.selectAll')"
                    @change="toggleAll($event.target.checked)"
                  />
                </th>
                <th>{{ t('restocking.table.sku') }}</th>
                <th>{{ t('restocking.table.name') }}</th>
                <th>{{ t('restocking.table.trend') }}</th>
                <th class="num">{{ t('restocking.table.quantity') }}</th>
                <th class="num">{{ t('restocking.table.unitCost') }}</th>
                <th class="num">{{ t('restocking.table.lineTotal') }}</th>
                <th class="num">{{ t('restocking.table.leadTime') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in items" :key="item.sku">
                <td class="col-check">
                  <input
                    type="checkbox"
                    :checked="!excludedSkus.has(item.sku)"
                    :aria-label="item.sku"
                    @change="toggleItem(item.sku, $event.target.checked)"
                  />
                </td>
                <td><strong>{{ item.sku }}</strong></td>
                <td>{{ translateProductName(item.name) }}</td>
                <td>
                  <span :class="['badge', item.trend]">{{ trendLabel(item.trend) }}</span>
                </td>
                <td class="num">{{ item.quantity }}</td>
                <td class="num">{{ currencySymbol }}{{ formatNumber(item.unit_cost) }}</td>
                <td class="num"><strong>{{ currencySymbol }}{{ formatNumber(item.line_total) }}</strong></td>
                <td class="num">{{ item.lead_time_days }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { api } from '../api'
import { useI18n } from '../composables/useI18n'

export default {
  name: 'Restocking',
  setup() {
    const { t, currentCurrency, currentLocale, translateProductName } = useI18n()

    // Same symbol-only approach as Orders.vue (amounts are not converted)
    const currencySymbol = computed(() => (currentCurrency.value === 'JPY' ? '¥' : '$'))

    const initialLoading = ref(true)
    const refreshing = ref(false)
    // Page-level error: only for init failure (replaces the whole page)
    const error = ref(null)
    // Inline error for failed recommendation refreshes (slider/table stay usable)
    const refreshError = ref(null)
    const submitError = ref(null)
    const submitting = ref(false)
    const orderResult = ref(null)

    const budget = ref(0)
    const sliderMax = ref(0)
    const items = ref([])
    // The budget the current `items` were computed for. `budget` moves instantly
    // with the slider while `items` lag (debounce + request), so anything that
    // must match the displayed items (remaining, order POST) uses this instead.
    const loadedBudget = ref(null)
    // Deselections survive refreshes; SKUs not in this set (incl. newly
    // recommended ones) are ticked by default. Replaced, never mutated, so
    // Vue tracks it.
    const excludedSkus = ref(new Set())
    // True once an order succeeded, until budget or selection changes
    // (guards against an accidental duplicate submission)
    const orderPlaced = ref(false)
    const debouncePending = ref(false)
    // Set by init() when it assigns budget, so the budget watcher doesn't
    // schedule a redundant second load
    let suppressNextBudgetWatch = false

    const DEBOUNCE_MS = 250
    let debounceTimer = null
    // Monotonic id so a slow, stale response never overwrites a newer one
    let requestId = 0

    const loadRecommendations = async () => {
      const myId = ++requestId
      const requested = budget.value
      refreshing.value = true
      try {
        const data = await api.getRestockingRecommendations(budget.value)
        if (myId !== requestId) return
        items.value = data.items
        loadedBudget.value = requested
        refreshError.value = null
      } catch (err) {
        if (myId !== requestId) return
        refreshError.value = t('restocking.loadFailed') + ': ' + (err.response?.data?.detail || err.message)
      } finally {
        if (myId === requestId) refreshing.value = false
      }
    }

    // Initial call with budget=0 only to learn max_budget (slider upper bound)
    const init = async () => {
      try {
        const data = await api.getRestockingRecommendations(0)
        sliderMax.value = Math.ceil(data.max_budget / 50) * 50
        // Default to the full budget so the page opens with recommendations
        if (budget.value !== sliderMax.value) suppressNextBudgetWatch = true
        budget.value = sliderMax.value
      } catch (err) {
        error.value = t('restocking.loadFailed') + ': ' + (err.response?.data?.detail || err.message)
      } finally {
        initialLoading.value = false
      }
    }

    // Debounce slider drags so we don't fire a request per step
    watch(budget, () => {
      if (suppressNextBudgetWatch) {
        suppressNextBudgetWatch = false
        return
      }
      orderResult.value = null
      orderPlaced.value = false
      clearTimeout(debounceTimer)
      debouncePending.value = true
      debounceTimer = setTimeout(() => {
        debouncePending.value = false
        loadRecommendations()
      }, DEBOUNCE_MS)
    })

    // Round to cents so float noise can't produce "-$0.00"
    const toCents = (n) => Math.round(n * 100) / 100

    const selectedItems = computed(() => items.value.filter(i => !excludedSkus.value.has(i.sku)))
    const selectedTotal = computed(() => toCents(selectedItems.value.reduce((sum, i) => sum + i.line_total, 0)))
    const remaining = computed(() => toCents((loadedBudget.value ?? budget.value) - selectedTotal.value))

    // Items must be fresh for the current slider position before ordering
    const canPlaceOrder = computed(() =>
      selectedItems.value.length > 0 &&
      !submitting.value &&
      !refreshing.value &&
      !debouncePending.value &&
      loadedBudget.value === budget.value &&
      !orderPlaced.value
    )
    // An order arrives when its slowest item does
    const orderLeadTime = computed(() =>
      selectedItems.value.reduce((max, i) => Math.max(max, i.lead_time_days), 0)
    )
    const allSelected = computed(() => items.value.length > 0 && selectedItems.value.length === items.value.length)

    const toggleAll = (checked) => {
      const next = new Set(excludedSkus.value)
      items.value.forEach(i => (checked ? next.delete(i.sku) : next.add(i.sku)))
      excludedSkus.value = next
      orderPlaced.value = false
    }

    const toggleItem = (sku, checked) => {
      const next = new Set(excludedSkus.value)
      if (checked) next.delete(sku)
      else next.add(sku)
      excludedSkus.value = next
      orderPlaced.value = false
    }

    const placeOrder = async () => {
      if (!canPlaceOrder.value) return
      submitting.value = true
      submitError.value = null
      orderResult.value = null
      try {
        orderResult.value = await api.createRestockingOrder({
          items: selectedItems.value.map(i => ({ sku: i.sku, quantity: i.quantity })),
          budget: loadedBudget.value
        })
        orderPlaced.value = true
      } catch (err) {
        const detail = err.response?.data?.detail
        // FastAPI 422 detail may be a list of validation errors
        const msg = Array.isArray(detail) ? detail.map(d => d.msg).join('; ') : detail
        submitError.value = msg || t('restocking.submitFailed')
      } finally {
        submitting.value = false
      }
    }

    const formatNumber = (n) => n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    const formatMoney = (n) => `${currencySymbol.value}${formatNumber(n)}`

    const formatDate = (dateString) => {
      const d = new Date(dateString)
      if (isNaN(d.getTime())) return ''
      return d.toLocaleDateString(currentLocale.value === 'ja' ? 'ja-JP' : 'en-US', {
        year: 'numeric', month: 'short', day: 'numeric'
      })
    }

    const trendLabel = (trend) => {
      const key = `restocking.trend.${trend}`
      const label = t(key)
      return label === key ? trend : label
    }

    onMounted(async () => {
      await init()
      // Exactly one initial load (the budget watcher is suppressed for init's change)
      if (!error.value) await loadRecommendations()
    })

    onBeforeUnmount(() => clearTimeout(debounceTimer))

    return {
      t, currencySymbol, initialLoading, refreshing, error, refreshError, submitError, submitting, orderResult,
      budget, sliderMax, items, excludedSkus, toggleItem, canPlaceOrder, selectedItems, selectedTotal, remaining,
      orderLeadTime, allSelected, toggleAll, placeOrder, formatMoney, formatNumber, formatDate,
      trendLabel, translateProductName
    }
  }
}
</script>

<style scoped>
.budget-card {
  padding: 1.25rem 1.5rem;
  margin-bottom: 1.5rem;
}

.budget-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  margin-bottom: 0.75rem;
}

.budget-label {
  font-size: 0.875rem;
  font-weight: 500;
  color: #64748b;
}

.budget-readout {
  font-size: 1.5rem;
  font-weight: 700;
  color: #0f172a;
}

.budget-slider {
  width: 100%;
  accent-color: #0f172a;
}

.budget-scale {
  display: flex;
  justify-content: space-between;
  font-size: 0.75rem;
  color: #64748b;
}

.col-check {
  width: 40px;
}

.num {
  text-align: right;
}

.refresh-error {
  margin: 1rem 1.5rem 0;
}

.stale {
  opacity: 0.6;
}

.place-order-btn {
  background: #0f172a;
  color: white;
  border: none;
  border-radius: 6px;
  padding: 0.5rem 1.25rem;
  font-size: 0.875rem;
  font-weight: 500;
  cursor: pointer;
}

.place-order-btn:disabled {
  background: #94a3b8;
  cursor: not-allowed;
}

.confirmation {
  display: flex;
  flex-wrap: wrap;
  gap: 1.5rem;
  align-items: center;
  background: #f0fdf4;
  border: 1px solid #bbf7d0;
  color: #166534;
  border-radius: 8px;
  padding: 0.75rem 1rem;
  margin-bottom: 1.5rem;
}

.confirmation a {
  color: #2563eb;
  font-weight: 500;
}

.empty-state {
  padding: 2rem;
  text-align: center;
  color: #64748b;
}
</style>
