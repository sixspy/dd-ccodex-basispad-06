window.SleevesView = {
  props: ["rows", "shadows"],
  emits: ["refresh"],
  computed: {
    shadowSleeveIds() {
      return new Set((this.shadows || []).filter((s) => !s.consumed).map((s) => s.sleeve_id));
    }
  },
  template: `
  <div class="panel">
    <h3>策略纸面簿</h3>
    <table>
      <thead><tr><th>编码</th><th>名称</th><th>负责人</th><th>权益</th><th>敞口上限</th><th>正式状态</th><th>签核</th></tr></thead>
      <tbody>
        <tr v-for="r in rows" :key="r.id">
          <td>{{ r.code }}</td><td>{{ r.title }}</td><td>{{ r.owner }}</td>
          <td>{{ r.base_equity }}</td><td>{{ r.max_gross_exposure }}</td>
          <td><span class="tag" :class="r.status==='active'?'ok':(r.status==='frozen'?'warn':'')">{{ r.status }}</span></td>
          <td>
            <span v-if="r.status==='frozen' && shadowSleeveIds.has(r.id)" class="tag warn">
              影子解冻草案待第二签（簿仍冻结）
            </span>
            <span v-else>—</span>
          </td>
        </tr>
      </tbody>
    </table>
    <p class="meta" style="margin-top:8px">
      解冻须双人审批：申请人提交 unfreeze_sleeve 后，自批仅落影子草案；审批人≠申请人原子批准时正式状态才由 frozen 改 active。
    </p>
  </div>`
};
