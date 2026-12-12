package io.lanebox.demo.order;

import java.lang.annotation.ElementType;
import java.lang.annotation.Retention;
import java.lang.annotation.RetentionPolicy;
import java.lang.annotation.Target;

/** Runtime annotation matching LaneBox's JVM bytecode `@XxlJob` scanner contract. */
@Target(ElementType.METHOD)
@Retention(RetentionPolicy.RUNTIME)
public @interface XxlJob {
    String value();
    String init() default "";
    String destroy() default "";
}
