package ru.drive.demo;

public final class ProfitabilityPresentationTest {
    private static void unavailable(boolean known, double probability, double hourly) {
        ProfitabilityPresentation value = ProfitabilityPresentation.from(known, probability, hourly);
        assert value.text.equals("Оценка выгодности недоступна") : value.text;
        assert !value.text.contains("%") && !value.text.contains("₽");
        assert value.accessibility.contains("ИИ");
    }

    public static void main(String[] args) {
        ProfitabilityPresentation normal = ProfitabilityPresentation.from(true, .63425, 1540.2);
        assert normal.text.startsWith("Оценка выгодности: 63%\nРасчётная выручка: ") : normal.text;
        assert normal.text.replace('\u00a0', ' ').replace('\u202f', ' ').endsWith("1 540 ₽/ч") : normal.text;
        assert normal.accessibility.contains("Оценка ИИ") && normal.accessibility.contains("исторической категории");
        assert normal.accessibility.contains("не гарантия дохода");
        assert !normal.text.contains("порог") && !normal.text.contains("model");

        // A genuine zero prediction is different from an unavailable prediction.
        assert ProfitabilityPresentation.from(true, 0, 999).text.startsWith("Оценка выгодности: 0%");
        assert ProfitabilityPresentation.from(true, 1, 999).text.startsWith("Оценка выгодности: 100%");
        unavailable(false, .9, 5000); // Explicit cold/missing-checkpoint status wins.
        unavailable(true, Double.NaN, 5000);
        unavailable(true, Double.POSITIVE_INFINITY, 5000);
        unavailable(true, Double.NEGATIVE_INFINITY, 5000);
        unavailable(true, -.01, 5000);
        unavailable(true, 1.01, 5000);

        for (double hourly : new double[]{Double.NaN, Double.POSITIVE_INFINITY, Double.NEGATIVE_INFINITY, 0, -1}) {
            ProfitabilityPresentation value = ProfitabilityPresentation.from(true, .34, hourly);
            assert value.text.equals("Оценка выгодности: 34%") : value.text;
            assert !value.text.contains("₽");
        }
        System.out.println("PASS ProfitabilityPresentation: 14 cases; known/unknown predictions, numeric bounds, gross-rate availability, accessible proxy meaning");
    }
}
