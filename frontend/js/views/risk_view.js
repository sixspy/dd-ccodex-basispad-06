window.RiskView = {
  props: ["limits", "requests", "sleeves", "shadows"],
  emits: ["refresh"],
  data() {
    return { form: { code: "", sleeve_id: "", action: "freeze_sleeve" }, err: "" };
  },
  computed: {
    shadowRequestIds() {
      return new Set((this.shadows || []).filter((s) => !s.consumed).map((s) => s.request_id));
    }
  },
  methods: {
    async submit() {
      this.err = "";
      try {
        await BasisAPI.createRiskReq({
          code: this.form.code,
          sleeve_id: Number(this.form.sleeve_id),
          action: this.form.action,
          payload: {},
        });
        this.$emit("refresh");
      } catch (e) { this.err = e.message; }
    },
    async approve(id) {
      this.err = "";
      try {
        const r = await BasisAPI.approveRisk(id);
        if (r && r.shadow) {
          this.err = "自批仅落影子草案，正式簿仍冻结，须另一审批人原子批准";
        }
        this.$emit("refresh");
      } catch (e) { this.err = e.message; }
    },
    tagClass(r) {
      if (r.status === "approved") return "ok";
      if (r.status === "rejected") return "danger";
      if (this.shadowRequestIds.has(r.id)) return "warn";
      return "";
    },
    statusText(r) {
      if (r.status === "pending" && this.shadowRequestIds.has(r.id)) {
        return "pending · 影子草案(未解冻)";
      }
      return r.status;
    }
  },
  template: `
  <div>
    <div class="panel">
      <h3>限额</h3>
      <table>
        <thead><tr><th>ID</th><th>簿</th><th>标的</th><th>仓位上限</th><th>单笔名义</th><th>状态</th></tr></thead>
        <tbody>
          <tr v-for="r in limits" :key="r.id">
            <td>{{ r.id }}</td><td>{{ r.sleeve_id }}</td><td>{{ r.instrument_id }}</td>
            <td>{{ r.max_position }}</td><td>{{ r.max_order_notional }}</td><td>{{ r.status }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h3>风控申请（解冻须双人：申请人≠审批人）</h3>
      <div class="form-grid">
        <div><label>编码</label><input v-model="form.code" /></div>
        <div><label>策略簿</label>
          <select v-model="form.sleeve_id"><option value="">选择</option>
            <option v-for="s in sleeves" :value="s.id">{{ s.code }}</option></select></div>
        <div><label>动作</label>
          <select v-model="form.action">
            <option>freeze_sleeve</option><option>unfreeze_sleeve</option>
            <option>raise_limit</option><option>cut_limit</option>
          </select></div>
      </div>
      <div class="row"><button class="btn" @click="submit">提交申请</button></div>
      <div class="err" v-if="err">{{ err }}</div>
      <table style="margin-top:14px">
        <thead><tr><th>编码</th><th>簿</th><th>动作</th><th>正式状态</th><th>申请人</th><th>影子</th><th></th></tr></thead>
        <tbody>
          <tr v-for="r in requests" :key="r.id">
            <td>{{ r.code }}</td><td>{{ r.sleeve_id }}</td><td>{{ r.action }}</td>
            <td><span class="tag" :class="tagClass(r)">{{ statusText(r) }}</span></td>
            <td>{{ r.requested_by }}</td>
            <td>
              <span v-if="shadowRequestIds.has(r.id)" class="tag warn">shadow 仅草案</span>
              <span v-else>—</span>
            </td>
            <td><button class="btn secondary" v-if="r.status==='pending'" @click="approve(r.id)">批准</button></td>
          </tr>
        </tbody>
      </table>
      <p class="meta" style="margin-top:8px">
        影子草案不是已解冻：正式策略簿保持 frozen，须申请人之外的审批人原子批准后方可 active。
      </p>
    </div>
  </div>`
};
