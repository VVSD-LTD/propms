frappe.ui.form.on("IM Payment Settings", {
	refresh(frm) {
		const callbackUrl =
			window.location.origin +
			"/api/method/propms.api.v1.imbank.webhook.imbank_collection_callback";
		if (frm.doc.callback_url !== callbackUrl) {
			frm.set_value("callback_url", callbackUrl);
		}
		if (!frm.is_new()) {
			frm.add_custom_button(__("Test Token"), () => {
				frappe.call({
					method: "propms.api.v1.imbank.desk.test_token",
					freeze: true,
					callback(r) {
						if (r.message) {
							frappe.msgprint(r.message.message || "Done");
						}
					},
				});
			});
		}
	},
});
