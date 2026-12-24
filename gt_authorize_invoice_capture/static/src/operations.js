import { Component, onMounted, signal, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { user } from "@web/core/user";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { formatCurrency } from "@web/core/currency";
import { deserializeDate, deserializeDateTime, formatDate, formatDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";

const { DateTime } = luxon;

export class Operations extends Component {
    static template = "gt_authorize_invoice_capture.Operations";
    props = useProps({ ...standardActionServiceProps });

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.companies = user.activeCompanies;
        this.data = signal(null);
        this.error = signal("");
        this.busy = signal(false);
        this.reset = signal(0);
        this.filters = signal({ company: user.activeCompany.id, environment: "sandbox",
            merchant: "", ...this.period("month") });
        onMounted(() => this.load());
    }

    period(preset) {
        const today = DateTime.now().setZone(user.tz || "UTC");
        let start = today.startOf("month");
        let end = today.endOf("month");
        if (preset === "today" || preset === "week") {
            end = today;
            start = today.minus({ days: preset === "week" ? 6 : 0 });
        } else if (preset === "previous") {
            start = start.minus({ months: 1 });
            end = start.endOf("month");
        }
        return { preset, start: start.toISODate(), end: end.toISODate() };
    }

    async load(change = {}) {
        if (this.busy()) {
            return;
        }
        const f = { ...this.filters(), ...change };
        if (change.company || change.environment) {
            f.merchant = "";
        }
        const [provider, scope = ""] = f.merchant.split("/");
        this.busy.set(true);
        this.error.set("");
        let timer;
        try {
            const result = await Promise.race([
                this.orm.call("gt.authorize.operation", "dashboard",
                    [f.company, f.environment, f.start, f.end, Number(provider), scope]),
                new Promise((_, reject) => { timer = setTimeout(reject, 25000); }),
            ]);
            result.peak = Math.max(1, ...result.chart.flatMap(p => [p.captures, p.refunds]));
            this.data.set(result);
            this.filters.set(f);
        } catch (error) {
            this.reset.set(this.reset() + 1);
            if (error?.data?.name === "odoo.exceptions.AccessError") {
                this.data.set(null);
                this.error.set(_t("Access denied. Check your payment role and active companies."));
            } else {
                this.error.set(_t("Refresh failed. Check the date range and connection. Any figures shown are from the last successful read."));
            }
        } finally {
            clearTimeout(timer);
            this.busy.set(false);
        }
    }

    money(value) {
        return formatCurrency(value, this.data().currency);
    }

    stamp(value) {
        return value ? formatDateTime(deserializeDateTime(value, { tz: this.data().zone })) : _t("No successful poll");
    }

    date(value) {
        return formatDate(deserializeDate(value));
    }

    open(row) {
        return this.action.doAction(row.action || {
            type: "ir.actions.act_window", res_model: row.model, res_id: row.id, views: [[false, "form"]],
        });
    }
}

registry.category("actions").add("gt_authorize_invoice_capture.dashboard", Operations);
