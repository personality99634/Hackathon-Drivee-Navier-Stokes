package ru.drive.demo;

import java.text.NumberFormat;
import java.util.Locale;

/** Displays the server's proxy prediction without substituting missing values. */
final class ProfitabilityPresentation {
    final String text;
    final String accessibility;

    private ProfitabilityPresentation(String text, String accessibility) {
        this.text = text;
        this.accessibility = accessibility;
    }

    static ProfitabilityPresentation from(boolean known, double probability, double grossPerHour) {
        if (!known || !Double.isFinite(probability) || probability < 0 || probability > 1) {
            String unavailable = "Оценка выгодности недоступна";
            return new ProfitabilityPresentation(unavailable, unavailable + ". Нет достоверной оценки ИИ для этого заказа.");
        }
        String text = "Оценка выгодности: " + Math.round(probability * 100) + "%";
        if (Double.isFinite(grossPerHour) && grossPerHour > 0) {
            NumberFormat amount = NumberFormat.getIntegerInstance(new Locale("ru", "RU"));
            text += "\nРасчётная выручка: " + amount.format(grossPerHour) + " ₽/ч";
        }
        return new ProfitabilityPresentation(text, text + ". Оценка ИИ по исторической категории: "
                + "успешный заказ с высокой выручкой в час. Это не гарантия дохода.");
    }
}
