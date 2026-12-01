package ru.drive.demo;

import java.util.Collection;

/** Android-free projection of the server's relative-kilometre city geometry. */
final class OrderMapGeometry {
    static final class Point {
        final String zone;
        final double x, y;
        Point(String zone, double x, double y) {
            this.zone = zone;
            this.x = x;
            this.y = y;
        }
    }

    static final class Projection {
        final double centreX, centreY, scale, screenX, screenY;
        Projection(double centreX, double centreY, double scale, double screenX, double screenY) {
            this.centreX = centreX;
            this.centreY = centreY;
            this.scale = scale;
            this.screenX = screenX;
            this.screenY = screenY;
        }
        double x(double worldX) { return screenX + (worldX - centreX) * scale; }
        // Same orientation as the server panel: positive relative Y points upward.
        double y(double worldY) { return screenY - (worldY - centreY) * scale; }
    }

    static Projection fit(Collection<Point> points, double width, double height, double padding) {
        if (points.isEmpty()) return new Projection(0, 0, 1, width / 2, height / 2);
        double minX = Double.POSITIVE_INFINITY, maxX = Double.NEGATIVE_INFINITY;
        double minY = Double.POSITIVE_INFINITY, maxY = Double.NEGATIVE_INFINITY;
        for (Point point : points) {
            minX = Math.min(minX, point.x); maxX = Math.max(maxX, point.x);
            minY = Math.min(minY, point.y); maxY = Math.max(maxY, point.y);
        }
        double scale = Math.min(Math.max(1, width - padding * 2) / Math.max(1, maxX - minX),
                Math.max(1, height - padding * 2) / Math.max(1, maxY - minY));
        return new Projection((minX + maxX) / 2, (minY + maxY) / 2, scale, width / 2, height / 2);
    }

    private OrderMapGeometry() { }
}
