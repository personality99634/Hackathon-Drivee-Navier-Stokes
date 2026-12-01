package ru.drive.demo;

import java.util.Arrays;
import java.util.Collections;
import java.util.List;

/** Host tests protect the map's orientation and proportional district positions. */
public final class OrderMapGeometryTest {
    public static void main(String[] args) {
        List<OrderMapGeometry.Point> city = Arrays.asList(
                new OrderMapGeometry.Point("left", -12, 4),
                new OrderMapGeometry.Point("right", 18, 4),
                new OrderMapGeometry.Point("upper", 0, 20),
                new OrderMapGeometry.Point("lower", 0, -6));
        for (double[] viewport : new double[][]{{360, 232}, {320, 192}, {720, 400}}) {
            OrderMapGeometry.Projection fit = OrderMapGeometry.fit(city, viewport[0], viewport[1], 35);
            for (OrderMapGeometry.Point point : city) {
                require(fit.x(point.x) >= 34.99 && fit.x(point.x) <= viewport[0] - 34.99,
                        "Every city centre must fit horizontally");
                require(fit.y(point.y) >= 34.99 && fit.y(point.y) <= viewport[1] - 34.99,
                        "Every city centre must fit vertically");
            }
            require(fit.x(-12) < fit.x(18), "East/west orientation must match the server scheme");
            require(fit.y(20) < fit.y(-6), "Positive relative Y must appear above negative Y");
            require(Math.abs((fit.x(5)-fit.x(0))-(fit.y(0)-fit.y(5))) < 1e-8,
                    "Uniform scale must preserve district geometry on both axes");
        }
        OrderMapGeometry.Point same = new OrderMapGeometry.Point("1", 4, -2);
        OrderMapGeometry.Projection identical = OrderMapGeometry.fit(Arrays.asList(same, same, same),360,232,35);
        require(Double.isFinite(identical.scale), "Co-located driver and endpoints must remain finite");
        require(identical.x(4)==180 && identical.y(-2)==116,
                "Co-located driver and endpoints must share exactly one centre");
        OrderMapGeometry.Projection empty = OrderMapGeometry.fit(Collections.emptyList(),360,232,35);
        require(Double.isFinite(empty.scale), "Unavailable geometry must not produce NaN");
        System.out.println("PASS: city fit, shared-centre markers, uniform scale, server orientation, empty layout");
    }
    private static void require(boolean valid, String message) {
        if(!valid) throw new AssertionError(message);
    }
}
